import streamlit as st
import streamlit.components.v1 as components
import requests
import pandas as pd
import time as time_module
import io
import json
import uuid
import functools
from urllib.parse import quote as url_quote
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from supabase import create_client, Client

# pages/*.py scripts don't reliably get the repo root on sys.path the way
# the main app.py entrypoint does (Streamlit Cloud runs them in a way that
# broke this import in production) -- add it explicitly so the sibling
# conferences.py module (also used by app.py and docs/js/conferences.js)
# is always importable regardless of how/where Streamlit executes this page.
import os
import sys
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from conferences import conference_name_from_espn_id, team_matches_query
from shared import (
    remember_session_in_browser, forget_session_in_browser,
    get_current_season as _shared_get_current_season,
    get_current_season_id as _shared_get_current_season_id,
    is_global_super_admin as _shared_is_global_super_admin,
    is_league_admin as _shared_is_league_admin,
    get_league_players as _shared_get_league_players,
    fetch_all_rows as _shared_fetch_all_rows,
    compute_pool_summary,
    format_payout_bits,
    md_hard_breaks,
    render_text_file_uploader,
    render_rules_pdf_manager,
    TIEBREAKER_LABELS, TIEBREAKER_DESCRIPTIONS, TIEBREAKER_NONE_LABEL,
)
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont

# 1. Connection and Secrets Verification
SUPABASE_URL = st.secrets.get("SUPABASE_URL")
SUPABASE_KEY = st.secrets.get("SUPABASE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    st.error("Missing critical Supabase connection variables in Streamlit Secrets.")
    st.stop()

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


# lru_cache here is safe specifically because Streamlit redefines this
# function (a fresh, empty cache) on every single script rerun -- it's
# memoizing repeat calls WITHIN one run (this page calls get_current_season
# or get_current_season_id a few dozen times per run with CURRENT_LEAGUE_ID
# never changing mid-run), never caching the actual season data across
# reruns the way st.cache_data would. See get_current_season's own
# docstring in shared.py for why that would be unsafe here -- a season
# rollover needs every call AFTER it (i.e. every call in the NEXT rerun) to
# see the new season, which this still guarantees since the cache doesn't
# survive past this run.
@functools.lru_cache(maxsize=None)
def get_current_season():
    return _shared_get_current_season(supabase, CURRENT_LEAGUE_ID)


@functools.lru_cache(maxsize=None)
def get_current_season_id():
    return _shared_get_current_season_id(supabase, CURRENT_LEAGUE_ID)


# Tiebreaker chain: leagues.tiebreaker_rules is an ordered list of up to 3
# methods, tried in order until a tie breaks; an empty list means "no
# tiebreaker" -- tied players share a place, exactly today's behavior.
# TIEBREAKER_LABELS/DESCRIPTIONS/NONE_LABEL now live in shared.py (single
# source of truth also used by the Rules & Notices page) -- imported above.


def render_tiebreaker_picker(key_prefix, current_rules):
    """Three ordered dropdowns (method 1/2/3), each offering only methods
    not already picked by an earlier dropdown, plus "-- Don't use --" to
    end the chain early (or to skip it entirely at #1). Returns the
    resulting ordered list, ready to pass as p_tiebreaker_rules.
    current_rules is the league's existing leagues.tiebreaker_rules (a
    list, possibly empty) used to preselect each dropdown."""
    current_rules = current_rules or []
    chosen = []
    st.caption("Tried in order until the tie breaks. Leave blank for no tiebreaker — tied players will share the placement, same as today.")
    all_methods = ["head_to_head", "margin", "score_guess", "exact_score_guess"]
    for i in range(3):
        available = [m for m in all_methods if m not in chosen]
        options = [TIEBREAKER_NONE_LABEL] + [TIEBREAKER_LABELS[m] for m in available]
        default_method = current_rules[i] if i < len(current_rules) and current_rules[i] in available else None
        default_index = options.index(TIEBREAKER_LABELS[default_method]) if default_method else 0
        picked_label = st.selectbox(
            f"Tiebreaker #{i + 1}:", options=options, index=default_index, key=f"{key_prefix}_tiebreaker_{i}",
        )
        if picked_label == TIEBREAKER_NONE_LABEL:
            st.caption(TIEBREAKER_DESCRIPTIONS[None])
            break
        picked_method = available[options.index(picked_label) - 1]
        chosen.append(picked_method)
        st.caption(TIEBREAKER_DESCRIPTIONS[picked_method])
    return chosen


def _render_payout_place(label, key_prefix, default_type, default_pct, default_flat, fixed_pct=None):
    """One payout place's %/flat-$ toggle plus its matching value input --
    used for every place slot across all three payout modes so the three
    don't each hand-roll their own copy. fixed_pct is winner-take-all's
    single place: there's nothing to split among just one place, so a
    percentage choice there skips the number input entirely and just
    captions the fixed 100%, matching this app's behavior before flat
    amounts existed. Returns (type, pct_value, flat_value) -- the one not
    in use comes back as 0.0 rather than None, so callers can pass both
    straight into compute_pool_summary/the RPC without extra branching."""
    type_labels = {"pct": "%", "flat": "Flat $"}
    type_keys = list(type_labels.keys())
    type_choice_label = st.radio(
        label, options=[type_labels[k] for k in type_keys],
        index=type_keys.index(default_type) if default_type in type_keys else 0,
        key=f"{key_prefix}_type", horizontal=True,
    )
    ptype = type_keys[[type_labels[k] for k in type_keys].index(type_choice_label)]
    if ptype == "flat":
        flat_val = st.number_input(
            "Amount ($):", min_value=0.0, step=5.0, format="%.2f",
            value=float(default_flat or 0), key=f"{key_prefix}_flat",
        )
        return ptype, 0.0, flat_val
    if fixed_pct is not None:
        st.caption(f"{fixed_pct:g}% — the entire pool.")
        return ptype, fixed_pct, 0.0
    pct_val = st.number_input(
        "Percent:", min_value=0.0, max_value=100.0, step=1.0,
        value=float(default_pct or 0), key=f"{key_prefix}_pct",
    )
    return ptype, pct_val, 0.0


def _render_pct_total_caption(pct_total, has_pct_places):
    """The "adds up to 100%" check now only concerns the percentage-type
    places -- a flat place always pays its set amount regardless, so it's
    not part of what needs to add to 100. Shows nothing when every active
    place is flat (there's no percentage split left to validate). This is
    a heads-up only, not a save-blocker -- see the Save Changes handler."""
    if not has_pct_places:
        return
    (st.caption if abs(pct_total - 100) < 0.01 else st.warning)(
        f"Percentage places add up to {pct_total:g}% of what's left after any flat amounts (needs to be 100%)."
    )


def is_global_super_admin(uid):
    return _shared_is_global_super_admin(supabase, uid)


def is_league_admin(league_id, uid):
    return _shared_is_league_admin(supabase, league_id, uid)


def get_admin_leagues(uid):
    """Leagues this user can administer right now: every league, for a
    global super-admin ("you can see and manage every league"), or just the
    league(s) where they hold a league_members admin role otherwise."""
    if is_global_super_admin(uid):
        try:
            resp = supabase.table("leagues").select("id, name, invite_code").order("name").execute()
            return resp.data or []
        except Exception:
            return []
    try:
        resp = (
            supabase.table("league_members")
            .select("league_id, role, leagues(id, name, invite_code)")
            .eq("user_id", uid).eq("role", "admin").execute()
        )
        rows = resp.data or []
        return [
            {"id": r["leagues"]["id"], "name": r["leagues"]["name"], "invite_code": r["leagues"]["invite_code"]}
            for r in rows if r.get("leagues")
        ]
    except Exception:
        return []


@functools.lru_cache(maxsize=None)
# Same reasoning as get_current_season()/get_current_season_id() just
# above -- this page calls get_league_players with the same
# (league_id, order_by) pair many times in a single run (14+ call
# sites), never caching across reruns, just memoizing within this one.
def get_league_players(league_id, order_by=None):
    return _shared_get_league_players(supabase, league_id, order_by)


def required_pick_count(games_list):
    """How many picks are required for a week, given its games: a fixed
    number (today's behavior, and still the default), or every game on the
    slate -- e.g. for a playoff season where every game gets picked. Driven
    by the current season's pick_count_mode/pick_count_exact (see
    season-setup options)."""
    season = get_current_season()
    mode = (season or {}).get("pick_count_mode", "exact")
    if mode == "all":
        return len(games_list)
    return (season or {}).get("pick_count_exact", 7)


# Same "remember me" browser storage keys/helpers as app.py -- this page
# doesn't drive its own login (app.py does), but a successful refresh here
# needs to update the same saved tokens app.py's restore logic reads on the
# next visit, or they'd go stale even though the session is still good.
# remember_session_in_browser / forget_session_in_browser now live in
# shared.py (imported above).

st.title("⚙️ League Admin Panel")


@st.cache_data(ttl=60)
def fetch_live_scores_for_picks(games):
    """Same ESPN live/final score lookup as app.py's fetch_live_scores(), for
    the Admin > Picks tab's Score column -- only ever called for games this
    project's own `games.status` still has as not-final, so it's cheap (a
    fully graded week makes zero ESPN calls) and cached 60s like the main
    app page."""
    scores = {}
    if not games:
        return scores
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
    for g in games:
        games_by_league.setdefault(g.get("league"), []).append(g)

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

        # Bucket by the game's Eastern calendar date, not its raw UTC date --
        # ESPN's own "dates" param buckets a night game (e.g. an 8:15pm ET
        # kickoff, already past midnight UTC) under the Eastern date, so a
        # bare .strftime() on a UTC-aware datetime lands one day late and
        # silently never finds primetime games at all.
        unique_dates = sorted({d.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d") for d in kickoff_dates})

        for date_str in unique_dates:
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
                detail_clock = status_type.get("shortDetail") or status_type.get("detail", "")

                competitions = event.get("competitions", [{}])[0]
                competitors = competitions.get("competitors", [])
                home_node = next((c for c in competitors if c.get("homeAway") == "home"), {})
                away_node = next((c for c in competitors if c.get("homeAway") == "away"), {})

                scores[g_id] = {
                    "home_score": home_node.get("score", "0"),
                    "away_score": away_node.get("score", "0"),
                    "state": state,
                    "completed": completed,
                    "clock": detail_clock,
                }
    return scores


def nudge_off_whole_number(odds_string: str) -> str:
    """'PHI -6' -> 'PHI -5.5' -- shifts a whole-number spread half a point toward
    zero so a final margin can never land exactly on the spread (no pushes)."""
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
    """Same odd/even numbering as the weekly slate export: favorite=odd,
    underdog=even, assigned in chronological kickoff order. Tie-broken by
    game_id when two or more games share the exact same kickoff time (a
    common noon CFB slot, for instance) -- without a deterministic
    tiebreaker, Postgres/PostgREST don't guarantee row order, so this page
    and the player-facing app/PWA could each see a different tie-break order
    and number the same game differently."""
    sorted_games = sorted(week_games, key=lambda g: (g.get("kickoff_time") or "", g.get("game_id") or ""))
    numbers = {}
    for i, g in enumerate(sorted_games, start=1):
        numbers[g["game_id"]] = {"fav_num": 2 * i - 1, "und_num": 2 * i}
    return numbers


def colored_picks_richtext(picks_nums, win_nums, loss_nums):
    """A single cell's worth of comma-separated picks, with each number colored
    green (bold) if it covered, red with a strikethrough if it didn't -- the
    closest robust analog to a hand-drawn circle/slash that survives resizing,
    re-opening, and different spreadsheet apps. Black if not graded yet.
    IMPORTANT: never set .font on a cell holding this -- it silently wipes the
    rich text back to None. Style with InlineFont here instead."""
    win_set, loss_set = set(win_nums), set(loss_nums)
    green = InlineFont(color="FF008000", b=True)
    red = InlineFont(color="FFFF0000", b=True, strike=True)
    black = InlineFont(color="FF000000", b=True)
    blocks = []
    for i, n in enumerate(picks_nums):
        if i > 0:
            blocks.append(TextBlock(black, ","))
        font = green if n in win_set else red if n in loss_set else black
        blocks.append(TextBlock(font, str(n)))
    return CellRichText(blocks)


def section_week_selector(key_prefix, master_week, label="Week:"):
    """A per-section week picker that follows the master 'Target Grouping Week
    Number' above by default. Checking the override box is the deliberate
    confirmation step to pick a different week just for this one section."""
    override = st.checkbox(
        f"Use a different week for this section (currently following Week {int(master_week)})",
        key=f"{key_prefix}_override",
    )
    if override:
        _season_weeks = (get_current_season() or {}).get("season_weeks", 16)
        options = list(range(1, _season_weeks + 1))
        default_index = options.index(int(master_week)) if int(master_week) in options else 0
        return st.selectbox(label, options=options, index=default_index, key=f"{key_prefix}_week_value")
    st.caption(f"Following the master week selector above: **Week {int(master_week)}**")
    return int(master_week)


def confirm_cancel_buttons(confirm_label, cancel_key=None, confirm_disabled=False):
    """The Yes/Cancel button pair at the bottom of every confirm_* dialog
    below -- same two-column layout and primary/plain styling throughout;
    only the confirm button's label (and, where more than one Cancel
    button can render across a single dialog's steps, an explicit key)
    differ per call site. Returns (confirm_clicked, cancel_clicked)."""
    col_yes, col_no = st.columns(2)
    with col_yes:
        confirm_clicked = st.button(confirm_label, type="primary", use_container_width=True, disabled=confirm_disabled)
    with col_no:
        cancel_clicked = st.button("Cancel", use_container_width=True, key=cancel_key)
    return confirm_clicked, cancel_clicked


@st.dialog("⚠️ Confirm Removal")
def confirm_removal(info):
    st.write(f"Remove **{info['player']}**'s picks for **Week {info['week']}**? This cannot be undone.")

    remove_clicked, cancel_clicked = confirm_cancel_buttons("Yes, remove")

    if remove_clicked:
        if not info.get("user_id"):
            st.error("Couldn't find that player's user ID -- nothing was removed.")
        else:
            try:
                supabase.table("picks").delete().eq("user_id", info["user_id"]).eq("week_number", info["week"]).eq("season_id", info["season_id"]).execute()
                st.session_state.pending_removal = None
                st.rerun()
            except Exception as e:
                st.error(f"Database error: {e}")
    elif cancel_clicked:
        st.session_state.pending_removal = None
        st.rerun()


@st.dialog("⚠️ Delete Entire Week?")
def confirm_week_delete(info):
    detail = f"This will permanently delete **{info['games_count']} game(s)** for Week {info['week']}"
    if info["picks_count"]:
        detail += f", along with **{info['picks_count']} pick(s)** from **{info['players_count']} player(s)**"
    detail += ". This cannot be undone."
    st.write(detail)

    confirm_clicked, cancel_clicked = confirm_cancel_buttons(f"Yes, delete Week {info['week']}")

    if confirm_clicked:
        try:
            supabase.table("picks").delete().eq("week_number", info["week"]).eq("season_id", info["season_id"]).execute()
            supabase.table("games").delete().eq("week_number", info["week"]).eq("season_id", info["season_id"]).execute()
            st.session_state.pending_week_delete = None
            st.rerun()
        except Exception as e:
            st.error(f"Database error: {e}")
    elif cancel_clicked:
        st.session_state.pending_week_delete = None
        st.rerun()


@st.dialog("⚠️ Confirm Merge")
def confirm_merge(info):
    if not info.get("completed"):
        st.write(
            f"This will move **{info['from_picks_count']} pick(s)** from **{info['from_name']}** "
            f"into **{info['to_name']}**, then remove {info['from_name']}'s separate entry."
        )
        if info["conflict_weeks"]:
            st.warning(
                f"Week(s) {info['conflict_weeks']} already have picks under {info['to_name']} for the same "
                "game(s) -- those weeks will be SKIPPED to avoid duplicates. You'll need to sort those out by hand."
            )
        if info.get("carry_payment"):
            method_label = info.get("from_payment_method") or "no method set"
            st.info(
                f"{info['from_name']} is marked **paid** ({method_label}) but {info['to_name']} isn't yet -- "
                f"that payment status will carry over to {info['to_name']}."
            )
        st.write("This cannot be undone.")

        confirm_clicked, cancel_clicked = confirm_cancel_buttons("Yes, merge")

        if confirm_clicked:
            try:
                from_picks = supabase.table("picks").select("*").eq("user_id", info["from_id"]).execute().data
                conflict_weeks = set(info["conflict_weeks"])
                moved = 0
                for p in from_picks:
                    if p["week_number"] in conflict_weeks:
                        continue
                    supabase.table("picks").update({
                        "user_id": info["to_id"], "username": info["to_name"],
                    }).eq("id", p["id"]).execute()
                    moved += 1

                if info.get("carry_payment"):
                    # Scoped to this league -- paid/payment_method live on
                    # league_members now, not on the global players row.
                    supabase.table("league_members").update({
                        "paid": True,
                        "payment_method": info.get("from_payment_method"),
                        "payment_method_other": info.get("from_payment_method_other"),
                    }).eq("league_id", CURRENT_LEAGUE_ID).eq("user_id", info["to_id"]).execute()

                # Carry submission timestamps over too, so a manual entry's
                # submission-time history (e.g. picks an admin logged for them
                # before they had their own account) shows up under the real
                # account after the merge instead of being orphaned. Skip the
                # same conflict weeks the picks themselves skipped, and this is
                # an UPDATE (not an insert), so it won't fire the "picks
                # submitted" push notification again.
                try:
                    from_submissions = supabase.table("pick_submissions").select("id, week_number").eq("user_id", info["from_id"]).execute().data or []
                    for s in from_submissions:
                        if s["week_number"] in conflict_weeks:
                            continue
                        supabase.table("pick_submissions").update({
                            "user_id": info["to_id"], "username": info["to_name"],
                        }).eq("id", s["id"]).execute()
                except Exception:
                    pass  # non-critical -- the picks themselves already moved

                remaining = supabase.table("picks").select("id").eq("user_id", info["from_id"]).execute().data
                removed_entry = False
                if not remaining:
                    supabase.table("players").delete().eq("id", info["from_id"]).execute()
                    removed_entry = True

                info["completed"] = True
                info["moved"] = moved
                info["removed_entry"] = removed_entry
                st.session_state.pending_merge = info
                st.rerun()
            except Exception as e:
                st.error(f"Database error: {e}")
        elif cancel_clicked:
            st.session_state.pending_merge = None
            st.rerun()
    else:
        st.success(f"Moved {info['moved']} pick(s) into {info['to_name']}.")
        if not info.get("removed_entry"):
            st.warning(f"{info['from_name']}'s entry was kept because some weeks were skipped due to conflicts.")
        if st.button("Close", use_container_width=True):
            st.session_state.pending_merge = None
            st.rerun()


@st.dialog("⚠️ Delete This Player?")
def confirm_delete_player(info):
    if info.get("in_other_leagues"):
        detail = (
            f"**{info['name']}** is also in another league, so this will only remove them from "
            "**this** league -- their account and picks elsewhere are untouched."
        )
    else:
        detail = f"This will permanently delete **{info['name']}**"
        if info["picks_count"]:
            detail += f", along with **{info['picks_count']} pick(s)** across **{info['weeks_count']} week(s)**"
        detail += ". This cannot be undone."
    st.write(detail)

    confirm_clicked, cancel_clicked = confirm_cancel_buttons(
        "Yes, remove" if info.get("in_other_leagues") else "Yes, delete"
    )

    if confirm_clicked:
        try:
            if info.get("in_other_leagues"):
                supabase.table("league_members").delete().eq("league_id", CURRENT_LEAGUE_ID).eq("user_id", info["player_id"]).execute()
            else:
                supabase.table("picks").delete().eq("user_id", info["player_id"]).execute()
                supabase.table("players").delete().eq("id", info["player_id"]).execute()
            st.session_state.pending_player_delete = None
            st.rerun()
        except Exception as e:
            st.error(f"Database error: {e}")
    elif cancel_clicked:
        st.session_state.pending_player_delete = None
        st.rerun()


@st.dialog("⚠️ Delete This League?")
def confirm_delete_league(info):
    if info["step"] == "explain":
        st.write(
            f"This will permanently delete **{info['league_name']}** -- its "
            f"**{info['members_count']} member(s)**, **{info['seasons_count']} season(s)**, "
            f"**{info['games_count']} game(s)**, **{info['picks_count']} pick(s)**, and "
            f"**{info['chat_count']} chat message(s)**."
        )
        st.write("Everyone in this league will lose access to it immediately. This cannot be undone.")

        continue_clicked, cancel_clicked = confirm_cancel_buttons(
            "I Understand, Continue", cancel_key="delete_league_explain_cancel"
        )

        if continue_clicked:
            info["step"] = "code"
            info["code"] = uuid.uuid4().hex[:6].upper()
            st.session_state.pending_league_delete = info
            st.rerun()
        elif cancel_clicked:
            st.session_state.pending_league_delete = None
            st.rerun()
    else:
        st.write("As a second layer of protection, type this code exactly to confirm:")
        st.code(info["code"])
        typed_code = (st.text_input("Confirmation code:", key="delete_league_code_input") or "").strip().upper()
        st.caption(f"Deleting **{info['league_name']}** -- this is the last step and cannot be undone.")

        delete_clicked, cancel_clicked = confirm_cancel_buttons(
            "Permanently Delete League", cancel_key="delete_league_code_cancel",
            confirm_disabled=(typed_code != info["code"]),
        )

        if delete_clicked and typed_code == info["code"]:
            try:
                supabase.rpc("delete_league", {"p_league_id": info["league_id"]}).execute()
                st.session_state.pending_league_delete = None
                if CURRENT_LEAGUE_ID == info["league_id"]:
                    st.session_state.pop("current_admin_league_id", None)
                st.success(f"{info['league_name']} has been deleted.")
                st.rerun()
            except Exception as e:
                st.error(f"Database error: {e}")
        elif cancel_clicked:
            st.session_state.pending_league_delete = None
            st.rerun()


def grade_pick_vs_final_game(pick, game, grading_method):
    """Returns (result, margin) for a single pick against a game that's
    already final, using only data already stored on the game/pick rows
    -- no live score fetch needed, since nothing about a final game's
    outcome changes after the fact. Shared by every place that writes a
    pick straight to the table outside the normal weekly grading pass
    (manually entering/correcting a pick for a player without a login,
    approving a pick-change request) so a pick landing on an
    already-decided game is graded the instant it's saved, instead of
    sitting blank until someone remembers to re-run "Grade This Week"
    for a week whose games are already final -- that gap is exactly what
    left a manually-added player's picks permanently ungraded once
    (2026-12-21). The Grading tab's own catch-up pass (see "Grade
    Finished Games" below) remains as a safety net for anything that
    still slips past this. Returns (None, None) if the game is missing a
    stored score -- shouldn't happen for a truly final game, but don't
    guess if it does."""
    if game.get("home_score") is None or game.get("away_score") is None:
        return None, None
    fav_is_home = bool(game.get("favorite_team_home"))
    fav_score = game["home_score"] if fav_is_home else game["away_score"]
    und_score = game["away_score"] if fav_is_home else game["home_score"]
    spread_num_str = (game.get("spread_value") or "").rsplit(" ", 1)[-1]
    try:
        spread_num = float(spread_num_str)
    except ValueError:
        spread_num = 0.0
    if grading_method == "straight_up":
        pick_margin = fav_score - und_score
    else:
        locked_spread_str = (pick.get("spread_at_pick") or game.get("spread_value") or "").rsplit(" ", 1)[-1]
        try:
            locked_spread_num = float(locked_spread_str)
        except ValueError:
            locked_spread_num = spread_num
        pick_margin = (fav_score + locked_spread_num) - und_score
    pick_winning_team = game.get("favorite_team") if pick_margin > 0 else game.get("underdog_team")
    picked_favorite = pick.get("selected_team") == game.get("favorite_team")
    player_margin = pick_margin if picked_favorite else -pick_margin
    result = "win" if pick.get("selected_team") == pick_winning_team else "loss"
    return result, player_margin


@st.dialog("✍️ Confirm Picks Submission")
def confirm_manual_picks_save(info):
    st.write(f"You are submitting picks for **{info['player']}** — **Week {info['week']}**.")
    st.dataframe(info["preview_rows"], use_container_width=True, hide_index=True)

    confirm_clicked, cancel_clicked = confirm_cancel_buttons("Yes, save")

    if confirm_clicked:
        try:
            _season_id = get_current_season_id()
            # Grade immediately against any game that's already final --
            # see grade_pick_vs_final_game's own docstring for why this
            # matters. One batched fetch for every game involved, plus
            # this season's grading method, rather than a query per pick.
            _game_ids = [item["game_id"] for item in info["resolved"]]
            _games_by_id = {}
            if _game_ids:
                _games_by_id = {
                    g["game_id"]: g
                    for g in (supabase.table("games").select("*").in_("game_id", _game_ids).execute().data or [])
                }
            _grading_method = (get_current_season() or {}).get("grading_method", "spread")

            supabase.table("picks").delete().eq("user_id", info["user_id"]).eq("week_number", info["week"]).eq("season_id", _season_id).execute()
            for item in info["resolved"]:
                _pick_row = {
                    "user_id": info["user_id"],
                    "username": info["player"],
                    "week_number": info["week"],
                    "game_id": item["game_id"],
                    "selected_team": item["team"],
                    "spread_at_pick": item["spread"],
                    "season_id": _season_id,
                }
                _game = _games_by_id.get(item["game_id"])
                if _game and _game.get("status") == "final":
                    _result, _margin = grade_pick_vs_final_game(_pick_row, _game, _grading_method)
                    if _result is not None:
                        _pick_row["result"] = _result
                        _pick_row["margin"] = _margin
                supabase.table("picks").insert(_pick_row).execute()
            # Log a submission event too, same as a player submitting their own
            # picks, so this player shows a real submission time (not "not yet
            # submitted") on the Submitted Picks tab even though an admin
            # entered these on their behalf.
            try:
                supabase.table("pick_submissions").insert({
                    "user_id": info["user_id"],
                    "username": info["player"],
                    "week_number": info["week"],
                    "picks_count": len(info["resolved"]),
                    "season_id": _season_id,
                }).execute()
            except Exception:
                pass  # non-critical -- the picks themselves are already saved
            st.session_state.pending_manual_picks_save = None
            st.rerun()
        except Exception as e:
            st.error(f"Database error: {e}")
    elif cancel_clicked:
        st.session_state.pending_manual_picks_save = None
        st.rerun()

# 2. USER ACCESSIBILITY ROLE DATABASE CHECK
if "user" not in st.session_state or not st.session_state.user:
    st.warning("Please log in on the home page first.")
    st.stop()

if st.session_state.get("access_token"):
    try:
        supabase.auth.set_session(st.session_state.access_token, st.session_state.refresh_token)
    except Exception:
        # Same fix as app.py: set_session() should silently refresh an
        # expired access token on its own, but supabase-py has had real
        # bugs where a refresh that actually succeeds still surfaces as a
        # failure -- so try one explicit refresh before treating this as a
        # genuine logout.
        try:
            refreshed = supabase.auth.refresh_session(st.session_state.refresh_token)
            st.session_state.access_token = refreshed.session.access_token
            st.session_state.refresh_token = refreshed.session.refresh_token
            remember_session_in_browser(refreshed.session.access_token, refreshed.session.refresh_token)
        except Exception:
            st.session_state.user = None
            st.session_state.access_token = None
            st.session_state.refresh_token = None
            forget_session_in_browser()
            st.session_state["_just_logged_out"] = True
            st.warning("Your session expired -- please log in again on the home page.")
            st.stop()

user_id = st.session_state.user.id
IS_SUPER_ADMIN = is_global_super_admin(user_id)
admin_leagues = get_admin_leagues(user_id)

if not admin_leagues:
    st.error("🚫 Access Denied. You're not an admin of any league.")
    st.stop()

if len(admin_leagues) == 1:
    CURRENT_LEAGUE = admin_leagues[0]
else:
    _remembered_admin_league_id = st.session_state.get("current_admin_league_id")
    _admin_league_idx = next(
        (i for i, l in enumerate(admin_leagues) if l["id"] == _remembered_admin_league_id), 0
    )
    CURRENT_LEAGUE = st.sidebar.selectbox(
        "Administering league", options=admin_leagues, index=_admin_league_idx,
        format_func=lambda l: l["name"], key="admin_league_selector",
    )
st.session_state["current_admin_league_id"] = CURRENT_LEAGUE["id"]
CURRENT_LEAGUE_ID = CURRENT_LEAGUE["id"]
is_admin = True

if IS_SUPER_ADMIN:
    st.markdown(
        '<div style="display:flex; justify-content:flex-end; margin-bottom:-6px;">'
        '<span style="background:rgba(255,215,0,0.16); color:#ffd700; font-size:0.7rem; '
        'font-weight:700; padding:3px 9px; border-radius:999px; letter-spacing:0.02em;">'
        'Super Admin</span></div>',
        unsafe_allow_html=True,
    )

st.success(f"🔓 Commissioner Dashboard Unlocked! — Administering **{CURRENT_LEAGUE['name']}**")

# Bidirectional week sync with the main app page (and Leaderboard), via a single
# shared "global_week" value. IMPORTANT: Streamlit deletes a widget's own
# session_state key entirely when you navigate away from the page it's on, so
# the widget key ("active_week") must be reseeded from global_week whenever
# it's missing -- not just "when global_week last changed" (that was the actual
# bug: the key can vanish from navigation even when global_week hasn't changed
# at all, and the old code only checked the latter).
if "global_week" not in st.session_state:
    st.session_state["global_week"] = 1

if "active_week" not in st.session_state:
    st.session_state["active_week"] = st.session_state["global_week"]

_active_week_season_weeks = (get_current_season() or {}).get("season_weeks", 16)
active_week = st.selectbox(
    "Target Grouping Week Number (For Player Submissions):",
    options=list(range(1, _active_week_season_weeks + 1)), key="active_week",
)

if active_week != st.session_state["global_week"]:
    st.session_state["global_week"] = active_week


tab_setup, tab_picks, tab_grading, tab_players, tab_exports, tab_requests, tab_leagues = st.tabs([
    "🗓️ Weekly Setup", "📋 Picks", "🏁 Grading", "👥 Players", "📤 Exports", "🗳️ Requests & Votes", "🏈 Leagues",
])

with tab_setup:
    # 📅 3. CALENDAR DATE SELECTOR
    st.subheader("📆 Select Custom Game Extraction Windows")
    selected_range = st.date_input(
        "Select Date Boundaries:",
        value=(datetime.today().date(), datetime.today().date()),
        help="Choose two specific calendar dates to set your pool window."
    )

    st.write("---")

    # 4. CHRONOLOGICAL DATE-DRIVEN AUTOMATED SYNCER
    def run_espn_sync(target_week: int, start_date, end_date):
        # Spread Lock: once lock-spreads has stamped spread_locked_at on
        # this week's games, re-pulling is blocked outright -- the whole
        # point of locking is that the number everyone's picking against
        # can't move again, not even by an accidental re-pull.
        _spread_lock_check = supabase.table("games").select("spread_locked_at") \
            .eq("week_number", target_week).eq("season_id", get_current_season_id()) \
            .not_.is_("spread_locked_at", "null").limit(1).execute().data
        if _spread_lock_check:
            st.error(
                f"🔒 Week {target_week}'s spreads are locked -- re-pulling is blocked so the number everyone's "
                "picking against can't change. Remove the spread lock in the Spread Lock section below first "
                "if you really need to re-pull this week."
            )
            return

        start_utc_str = datetime.combine(start_date, time.min).replace(tzinfo=timezone.utc).strftime("%Y%m%d")
        end_utc_str = datetime.combine(end_date, time.max).replace(tzinfo=timezone.utc).strftime("%Y%m%d")

        with st.spinner(f"Downloading game schedules from {start_date} to {end_date}..."):
            try:
                # Wipe previous entries for the selected grouping week to avoid duplication
                supabase.table("games").delete().eq("week_number", target_week).eq("season_id", get_current_season_id()).execute()

                # ESPN's scoreboard endpoint used to accept a "YYYYMMDD-YYYYMMDD"
                # date range, but it now rejects any hyphenated range with an HTTP
                # 400 ("Failed to get events endpoint.") -- only a single bare date
                # works. So instead of one request per league covering the whole
                # window, issue one request per league PER DAY in the window.
                num_days = (end_date - start_date).days + 1
                window_dates = [
                    (start_date + timedelta(days=n)).strftime("%Y%m%d") for n in range(num_days)
                ]
                # Which sport(s) to sync from is a season-setup option (e.g. a
                # CFB Playoffs season syncs CFB only, no NFL playoff games mixed
                # in) -- defaults to both, matching every season before this.
                _sync_leagues = (get_current_season() or {}).get("sync_leagues") or ["NFL", "CFB"]
                # A Playoff Bracket season (single-sport by construction, see
                # the league_format check above) should only ever pull in the
                # real playoff games -- ESPN's CFB scoreboard for a given date
                # returns EVERY FBS game with a posted line, which on a
                # playoff weekend includes unrelated non-CFP bowl games
                # kicking off the same day. Filtered below via each event's
                # own ESPN-supplied notes headline, not guessed.
                _is_playoff_bracket = (get_current_season() or {}).get("league_format") == "playoff_bracket"
                leagues_to_fetch = []
                for day_str in window_dates:
                    # ESPN also silently truncates CFB results to a fraction of
                    # the real slate when "limit" is set anywhere near/at 1000 (a
                    # value that used to work fine) -- 500 is comfortably under
                    # whatever their new cap is and still far more than any single
                    # day's games.
                    if "NFL" in _sync_leagues:
                        leagues_to_fetch.append({
                            "name": "NFL",
                            "url": "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
                            "params": {"limit": 500, "dates": day_str},
                        })
                    if "CFB" in _sync_leagues:
                        leagues_to_fetch.append({
                            "name": "CFB",
                            "url": "https://site.web.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
                            "params": {"limit": 500, "groups": 80, "dates": day_str},
                        })

                total_games_inserted = 0
                skipped_no_line = 0
                skipped_non_playoff = 0
                skipped_duplicate_fetch = 0
                # ESPN's scoreboard "dates" filter isn't a strict single-day
                # partition -- confirmed directly against the live API that
                # the same event can come back under more than one adjacent
                # date_str (a late-kickoff game straddling a UTC/Eastern day
                # boundary, or a bowl ESPN just lists across several days).
                # A two-(or more-)day admin window can then hand this loop
                # the exact same event twice; since each insert() below is a
                # plain INSERT (not an upsert), the second attempt would hit
                # games.game_id's unique constraint and fail the whole sync.
                # Tracked across the whole run (not reset per day/league) so
                # it catches a repeat from any earlier date_str too.
                seen_game_ids = set()
                earliest_kickoff_iso = None  # tracked below, for the default-lock-offset auto-insert
                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Referer": "https://www.espn.com/",
                    "Accept": "application/json",
                }

                for target_league in leagues_to_fetch:
                    api_call = requests.get(target_league["url"], params=target_league["params"], headers=headers, timeout=15)
                    if api_call.status_code != 200:
                        st.warning(f"{target_league['name']} request failed: HTTP {api_call.status_code}")
                        continue
                    time_module.sleep(2)  # ESPN's hidden API has been rate-limiting back-to-back requests

                    response_data = api_call.json()

                    for event in response_data.get("events", []):
                        game_id = event.get("id")
                        kickoff_time = event.get("date")
                        espn_game_id = f"espn_{game_id}"

                        if espn_game_id in seen_game_ids:
                            skipped_duplicate_fetch += 1
                            continue  # already pulled earlier in this same sync run
                        seen_game_ids.add(espn_game_id)

                        # Target index array zero nodes safely
                        competitions = event.get("competitions", [{}])[0]
                        competitors = competitions.get("competitors", [])

                        if _is_playoff_bracket and target_league["name"] == "CFB":
                            _notes = competitions.get("notes") or []
                            _is_cfp_game = any(
                                "college football playoff" in (n.get("headline") or "").lower()
                                for n in _notes if isinstance(n, dict)
                            )
                            if not _is_cfp_game:
                                skipped_non_playoff += 1
                                continue  # a same-day bowl/other FBS game, not part of the real bracket

                        # FIX: Safely read list array nodes for opening Vegas spreads
                        odds_array = competitions.get("odds", [])
                        has_line = bool(odds_array) and isinstance(odds_array, list)

                        home_node = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
                        away_node = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

                        home_team = home_node.get("team", {}).get("displayName", "Home Team")
                        away_team = away_node.get("team", {}).get("displayName", "Away Team")
                        home_abbr = home_node.get("team", {}).get("abbreviation", "").strip().upper()
                        away_abbr = away_node.get("team", {}).get("abbreviation", "").strip().upper()
                        # ESPN tags each CFB team with its own conferenceId right on the
                        # scoreboard response -- same source as the spread/kickoff time,
                        # so conference search can use ESPN's own data instead of a
                        # guess. NFL teams don't get a conferenceId here, so this is
                        # None for NFL games (search falls back to a static table then).
                        home_conference = conference_name_from_espn_id(home_node.get("team", {}).get("conferenceId"))
                        away_conference = conference_name_from_espn_id(away_node.get("team", {}).get("conferenceId"))

                        broadcasts = competitions.get("broadcasts") or event.get("broadcasts") or []
                        tv_names = broadcasts[0].get("names", []) if broadcasts and isinstance(broadcasts, list) else []
                        tv_network = ", ".join(tv_names)

                        if not has_line:
                            skipped_no_line += 1
                            continue  # no book has posted a spread for this one -- leave it out of the pool

                        odds_string = odds_array[0].get("details", "0.0")

                        fav_team, und_team = away_team, home_team
                        fav_home, und_home = False, True

                        # Prefer ESPN's explicit homeTeamOdds/awayTeamOdds
                        # "favorite" booleans -- unambiguous, and immune to
                        # the abbreviation mismatches below (e.g. the Buffalo
                        # Bulls: the odds "details" string says "BUF" while
                        # the team object's own abbreviation is "BUFF", which
                        # silently broke the old abbreviation-only matching
                        # and recorded Buffalo as the underdog despite being
                        # favored by the actual spread).
                        home_odds_node = odds_array[0].get("homeTeamOdds") or {}
                        away_odds_node = odds_array[0].get("awayTeamOdds") or {}

                        if home_odds_node.get("favorite") is True:
                            fav_team, und_team = home_team, away_team
                            fav_home, und_home = True, False
                        elif away_odds_node.get("favorite") is True:
                            fav_team, und_team = away_team, home_team
                            fav_home, und_home = False, True
                        elif odds_string != "0.0" and " " in odds_string:
                            # Fallback for the rare case the favorite flags are
                            # missing: match the odds string's abbreviation
                            # against BOTH home and away abbreviations, not
                            # just home -- and warn instead of silently
                            # guessing "away" when neither matches.
                            line_parts = odds_string.split(" ")
                            fav_abbr_extracted = line_parts[0].strip().upper()

                            if fav_abbr_extracted == home_abbr:
                                fav_team, und_team = home_team, away_team
                                fav_home, und_home = True, False
                            elif fav_abbr_extracted == away_abbr:
                                fav_team, und_team = away_team, home_team
                                fav_home, und_home = False, True
                            else:
                                st.warning(
                                    f"⚠️ Couldn't confidently match favorite for "
                                    f"{away_team} at {home_team} (odds said "
                                    f"'{fav_abbr_extracted}', home abbr='{home_abbr}', "
                                    f"away abbr='{away_abbr}') -- defaulted to away team "
                                    f"as favorite. Please double-check this game's "
                                    f"favorite/underdog in the Games table."
                                )

                        # A genuine POSTED pick'em (0-point) line -- keep the game, just default
                        # the home team to -0.5 so it can't push.
                        spread_is_zero = True
                        if odds_string != "0.0" and " " in odds_string:
                            try:
                                spread_is_zero = float(odds_string.rsplit(" ", 1)[1]) == 0
                            except ValueError:
                                spread_is_zero = True
                        if spread_is_zero:
                            fav_team, und_team = home_team, away_team
                            fav_home, und_home = True, False
                            odds_string = f"{home_abbr} -0.5"

                        total_games_inserted += 1
                        if kickoff_time and (earliest_kickoff_iso is None or kickoff_time < earliest_kickoff_iso):
                            earliest_kickoff_iso = kickoff_time

                        fav_conference = home_conference if fav_home else away_conference
                        und_conference = away_conference if fav_home else home_conference

                        # Save clean rows straight to your Supabase tables
                        supabase.table("games").insert({
                            "game_id": espn_game_id,
                            "game_number": total_games_inserted,
                            "league": target_league["name"],
                            "favorite_team": fav_team,
                            "underdog_team": und_team,
                            "favorite_team_home": fav_home,
                            "underdog_team_home": und_home,
                            "favorite_conference": fav_conference,
                            "underdog_conference": und_conference,
                            "spread_value": nudge_off_whole_number(odds_string),
                            "display_text": f"{away_team} at {home_team}",
                            "kickoff_time": kickoff_time,
                            "tv_network": tv_network,
                            "week_number": target_week,
                            "season_id": get_current_season_id(),
                        }).execute()

                _skip_note = f"skipped {skipped_no_line} with no spread"
                if _is_playoff_bracket:
                    _skip_note += f", {skipped_non_playoff} non-playoff games"
                if skipped_duplicate_fetch:
                    _skip_note += f", {skipped_duplicate_fetch} duplicate (already pulled this run)"
                st.success(
                    f"Success! Pulled {total_games_inserted} games with a posted line "
                    f"({_skip_note}) from {start_date} to {end_date} into Week {target_week}!"
                )

                if total_games_inserted > 0:
                    # Tells everyone (not just admins) the week is up, via the
                    # send-week-push Edge Function -- see its README. Only
                    # fires the FIRST time this week_number is ever pulled:
                    # week_number is UNIQUE on week_announcements, so a later
                    # re-pull (to fix a line, add a game, etc.) just hits a
                    # duplicate-key error here, which is caught and ignored
                    # rather than re-notifying everyone.
                    try:
                        supabase.table("week_announcements").insert({
                            "week_number": target_week, "created_by": user_id,
                        }).execute()
                    except Exception:
                        pass  # already announced -- stay quiet on a re-pull

                    # Default pick-lock offset is a season-setup option: when
                    # set, and no lock exists yet for this week, auto-set one
                    # at (earliest kickoff - offset) so the admin doesn't have
                    # to set a lock by hand every round (e.g. for a playoff
                    # season with several rounds in quick succession). The
                    # manual "Set / change the lock time" expander above
                    # always stays available as an override.
                    _season_for_lock = get_current_season()
                    _lock_offset_minutes = (_season_for_lock or {}).get("default_lock_offset_minutes")
                    if _lock_offset_minutes is not None and earliest_kickoff_iso:
                        try:
                            _existing_auto_lock = supabase.table("week_pick_locks").select("id") \
                                .eq("week_number", target_week).eq("season_id", get_current_season_id()) \
                                .maybe_single().execute().data
                            if not _existing_auto_lock:
                                _earliest_kickoff_dt = datetime.fromisoformat(earliest_kickoff_iso.replace("Z", "+00:00"))
                                _auto_lock_at = _earliest_kickoff_dt - timedelta(minutes=_lock_offset_minutes)
                                supabase.table("week_pick_locks").insert({
                                    "week_number": target_week, "lock_at": _auto_lock_at.isoformat(),
                                    "set_by": user_id, "season_id": get_current_season_id(),
                                }).execute()
                        except Exception:
                            pass  # non-critical -- admin can still set the lock manually above

                st.session_state.pending_refetch = None
                st.rerun()
            except Exception as e:
                st.error(f"ESPN Date Sync Failed: {e}")


    if st.button("🔄 Auto-Fetch Games by Selected Dates", type="primary"):
        if not (isinstance(selected_range, tuple) and len(selected_range) == 2):
            st.error("Validation Error: Please select both a start date and an end date on the calendar.")
        else:
            start_date, end_date = selected_range
            existing_picks = supabase.table("picks").select("user_id, username").eq("week_number", int(active_week)).eq("season_id", get_current_season_id()).execute().data
            if existing_picks:
                # One row per (player, game), not per player -- de-dupe down
                # to the distinct players for both the count and the
                # "who's locked in" list below. Falls back to the raw
                # user_id for an old row saved before username was tracked.
                _locked_players = sorted({p.get("username") or p["user_id"] for p in existing_picks})
                st.session_state.pending_refetch = {
                    "week": int(active_week),
                    "start": start_date,
                    "end": end_date,
                    "player_count": len(_locked_players),
                    "players": _locked_players,
                }
                st.rerun()
            else:
                run_espn_sync(int(active_week), start_date, end_date)

    pending = st.session_state.get("pending_refetch")
    if pending and pending["week"] == int(active_week):
        st.warning(
            f"⚠️ Spreads for Week {pending['week']} have already been locked in by {pending['player_count']} "
            "player(s)' picks. Re-pulling is safe for them -- each pick keeps grading against the exact spread "
            "it locked in, even if the number changes here. This only affects the spread shown to anyone who "
            "hasn't submitted yet."
        )
        with st.expander(f"👥 Show the {pending['player_count']} player(s) who've locked in"):
            _full_name_by_username = {p["username"]: p.get("full_name") for p in get_league_players(CURRENT_LEAGUE_ID)}
            st.dataframe(
                [
                    {"Display Name": _name, "Real Name": _full_name_by_username.get(_name) or "—"}
                    for _name in pending.get("players", [])
                ],
                use_container_width=True, hide_index=True,
            )
        col_go, col_cancel = st.columns(2)
        with col_go:
            if st.button("Yes, re-pull anyway", type="primary", key="confirm_refetch"):
                run_espn_sync(pending["week"], pending["start"], pending["end"])
        with col_cancel:
            if st.button("Cancel", key="cancel_refetch"):
                st.session_state.pending_refetch = None
                st.rerun()

    st.write("---")

    # 5. ADD A GAME MANUALLY
    st.subheader("➕ Add a Game Manually")
    with st.expander("Show / Hide"):
        st.caption("For games ESPN doesn't have, or a line you want to set yourself.")

        manual_week = section_week_selector("manual_week", active_week, "Week number:")

        with st.form("manual_add_game_form"):
            col1, col2 = st.columns(2)
            with col1:
                manual_fav_team = st.text_input("Favorite team name")
            with col2:
                manual_und_team = st.text_input("Underdog team name")

            manual_home_side = st.radio("Who's the home team?", ["Favorite", "Underdog"], horizontal=True)
            manual_spread = st.number_input("Spread (favorite's number, e.g. -6.5):", value=-3.0, step=0.5, format="%.1f")

            col3, col4 = st.columns(2)
            with col3:
                manual_kickoff_date = st.date_input("Kickoff date", key="manual_kickoff_date")
            with col4:
                manual_kickoff_time = st.time_input("Kickoff time (Eastern)", key="manual_kickoff_time")

            manual_tv = st.text_input("TV network (optional)")

            manual_submitted = st.form_submit_button("Add Game")

        if manual_submitted:
            if not manual_fav_team.strip() or not manual_und_team.strip():
                st.error("Please enter both team names.")
            else:
                fav_team, und_team = manual_fav_team.strip(), manual_und_team.strip()
                fav_home = manual_home_side == "Favorite"
                spread_num = manual_spread

                if spread_num == 0:
                    # Match the auto-fetch convention: a true pick'em defaults to the
                    # home team as a -0.5 favorite so it can never push.
                    if not fav_home:
                        fav_team, und_team = und_team, fav_team
                        fav_home = True
                    spread_str = f"{fav_team} -0.5"
                else:
                    spread_str = nudge_off_whole_number(f"{fav_team} {spread_num:.1f}")

                kickoff_dt_eastern = datetime.combine(manual_kickoff_date, manual_kickoff_time, tzinfo=ZoneInfo("America/New_York"))
                kickoff_iso = kickoff_dt_eastern.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

                try:
                    supabase.table("games").insert({
                        "game_id": f"manual_{uuid.uuid4().hex[:12]}",
                        "game_number": 0,
                        "league": "MANUAL",
                        "favorite_team": fav_team,
                        "underdog_team": und_team,
                        "favorite_team_home": fav_home,
                        "underdog_team_home": not fav_home,
                        "spread_value": spread_str,
                        "display_text": f"{und_team if fav_home else fav_team} at {fav_team if fav_home else und_team}",
                        "kickoff_time": kickoff_iso,
                        "tv_network": manual_tv.strip(),
                        "week_number": int(manual_week),
                        "season_id": get_current_season_id(),
                    }).execute()
                    st.success(f"Added {fav_team} vs {und_team} to Week {manual_week}.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Database error: {e}")

    st.write("---")

    # 5a. EDIT A GAME'S SPREAD
    st.subheader("✏️ Edit a Game's Spread")
    with st.expander("Show / Hide"):
        st.caption(
            "Correct a line ESPN has wrong, or update it after a late move. "
            "Anyone who already picked keeps grading against the spread they actually saw."
        )

        edit_spread_week = section_week_selector("edit_spread_week", active_week, "Week number:")
        week_games_for_edit = supabase.table("games").select("*").eq("week_number", edit_spread_week).eq("season_id", get_current_season_id()).execute().data

        if not week_games_for_edit:
            st.info(f"No games loaded for Week {edit_spread_week} yet.")
        else:
            numbers_map_edit = compute_game_numbers(week_games_for_edit)
            games_by_id_edit = {g["game_id"]: g for g in week_games_for_edit}

            # Two ways to pull up the game -- by team name or by its pick
            # number (same odd/even numbering used everywhere else in the
            # app) -- whichever's faster depends on what's in front of you.
            find_by = st.radio("Find the game by:", ["Team", "Game number"], horizontal=True, key="edit_spread_find_by")

            team_to_game_id = {}
            number_to_game_id = {}
            for g in week_games_for_edit:
                team_to_game_id[g.get("favorite_team", "")] = g["game_id"]
                team_to_game_id[g.get("underdog_team", "")] = g["game_id"]
                nums = numbers_map_edit.get(g["game_id"], {})
                number_to_game_id[nums["fav_num"]] = g["game_id"]
                number_to_game_id[nums["und_num"]] = g["game_id"]

            selected_edit_game_id = None
            if find_by == "Team":
                selected_edit_team = st.selectbox(
                    "Team:", ["— Select a team —"] + sorted(team_to_game_id.keys()), key="edit_spread_team_select"
                )
                if selected_edit_team != "— Select a team —":
                    selected_edit_game_id = team_to_game_id[selected_edit_team]
            else:
                selected_edit_number = st.selectbox(
                    "Game number:", ["— Select a number —"] + sorted(number_to_game_id.keys()), key="edit_spread_number_select"
                )
                if selected_edit_number != "— Select a number —":
                    selected_edit_game_id = number_to_game_id[selected_edit_number]

            if not selected_edit_game_id:
                st.info("Select a team or a game number above to pull up that game.")
            else:
                edit_game = games_by_id_edit[selected_edit_game_id]
                edit_fav_t = edit_game.get("favorite_team", "")
                edit_und_t = edit_game.get("underdog_team", "")
                current_spread_value = edit_game.get("spread_value") or ""
                current_spread_num_str = current_spread_value.rsplit(" ", 1)[-1] if " " in current_spread_value else "0.0"
                try:
                    current_spread_num = float(current_spread_num_str)
                except ValueError:
                    current_spread_num = 0.0

                st.write(f"**{edit_game.get('display_text') or f'{edit_und_t} at {edit_fav_t}'}**")
                st.caption(f"Currently: {edit_fav_t} {current_spread_num:+.1f}")

                # Occasionally ESPN's odds "details" string uses a different
                # abbreviation than the team's own `abbreviation` field (e.g.
                # the Buffalo Bulls: "BUF" in the odds string vs "BUFF" as
                # the team's recorded abbreviation), which can make the sync
                # label the wrong team as favorite even though spread_value
                # is correct. This swaps favorite/underdog (and which side
                # is home) without touching spread_value -- existing picks
                # are stored by team name and the spread they saw, not by a
                # favorite/underdog label, so they're unaffected by the swap.
                if st.button(
                    f"⇄ Swap: make {edit_und_t} the favorite",
                    key=f"swap_fav_und_{selected_edit_game_id}",
                ):
                    try:
                        supabase.table("games").update({
                            "favorite_team": edit_und_t,
                            "underdog_team": edit_fav_t,
                            "favorite_team_home": edit_game.get("underdog_team_home", False),
                            "underdog_team_home": edit_game.get("favorite_team_home", False),
                        }).eq("id", edit_game["id"]).execute()
                        st.success(f"Swapped -- {edit_und_t} is now the favorite, {edit_fav_t} the underdog.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Database error: {e}")

                new_spread_num = st.number_input(
                    f"New spread ({edit_fav_t}'s number, e.g. -6.5):",
                    value=current_spread_num, step=0.5, format="%.1f", key=f"edit_spread_value_{selected_edit_game_id}",
                )

                if st.button("Update Spread", type="primary", key=f"save_edit_spread_{selected_edit_game_id}"):
                    # Keep whatever team token was already in spread_value (ESPN
                    # stores an abbreviation there, a manually-added game stores
                    # the full name) -- nothing downstream reads it, only the
                    # trailing number, so there's no need to reconstruct it.
                    team_token = current_spread_value.rsplit(" ", 1)[0] if " " in current_spread_value else edit_fav_t
                    if new_spread_num == 0:
                        new_spread_str = f"{team_token} -0.5"
                    else:
                        new_spread_str = nudge_off_whole_number(f"{team_token} {new_spread_num:.1f}")
                    try:
                        if edit_game.get("spread_locked_at"):
                            st.error(
                                f"🔒 Week {edit_spread_week}'s spreads are locked -- remove the spread lock "
                                "first if you really need to change this game's spread."
                            )
                        else:
                            supabase.table("games").update({"spread_value": new_spread_str}).eq("id", edit_game["id"]).execute()
                        st.success(f"Updated {edit_fav_t} vs {edit_und_t} to {edit_fav_t} {new_spread_num:+.1f}.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Database error: {e}")

    st.write("---")

    # 10. DELETE WEEK'S SLATE
    st.subheader("🗑️ Delete Week's Slate")
    delete_week_num = section_week_selector("delete_week", active_week, "Week to delete:")

    if st.button("Delete This Week's Games", key="delete_week_btn"):
        _delete_week_season_id = get_current_season_id()
        games_for_delete = supabase.table("games").select("id").eq("week_number", delete_week_num).eq("season_id", _delete_week_season_id).execute().data
        picks_for_delete = supabase.table("picks").select("user_id").eq("week_number", delete_week_num).eq("season_id", _delete_week_season_id).execute().data

        st.session_state.pending_week_delete = {
            "week": delete_week_num,
            "season_id": _delete_week_season_id,
            "games_count": len(games_for_delete),
            "picks_count": len(picks_for_delete),
            "players_count": len(set(p["user_id"] for p in picks_for_delete)),
        }
        st.rerun()

    if st.session_state.get("pending_week_delete"):
        confirm_week_delete(st.session_state.pending_week_delete)

    st.write("---")


with tab_picks:

    st.subheader("🔑 Pending Late Picks (Pick Lock Exceptions)")
    st.caption(
        "A player who picks after the week's lock doesn't get blocked -- their picks are saved here as "
        "pending instead. Approving one writes those picks to the real picks table (replacing whatever "
        "they had on file before, if anything); denying one leaves their prior picks (if any) untouched "
        "and these are simply discarded."
    )
    pending_exceptions = (
        supabase.table("pick_lock_exceptions").select("*")
        .eq("status", "pending").eq("season_id", get_current_season_id())
        .order("requested_at", desc=True).execute().data or []
    )
    if not pending_exceptions:
        st.caption("No pending late picks.")
    else:
        for exc in pending_exceptions:
            with st.container(border=True):
                st.markdown(f"**{exc.get('username') or 'Unknown player'}** -- Week {exc['week_number']}")
                if exc.get("reason"):
                    st.write(f"_{exc['reason']}_")
                payload = exc.get("picks_payload") or []
                if payload:
                    picks_lines = "  \n".join(
                        f"- **{p.get('selected_team', '')}** (`{p.get('spread_at_pick', '')}`)" for p in payload
                    )
                    st.markdown(f"Picks submitted ({len(payload)}/7):  \n{picks_lines}")
                else:
                    st.caption("⚠️ No picks attached to this request.")
                st.caption(f"Requested {exc['requested_at']}")

                col_deny, col_approve = st.columns(2)
                with col_deny:
                    if st.button("❌ Deny", key=f"deny_exc_{exc['id']}"):
                        st.session_state[f"denying_exc_{exc['id']}"] = True
                with col_approve:
                    if st.button("✅ Approve", key=f"approve_exc_{exc['id']}"):
                        if payload:
                            # Upsert (keyed on the picks table's own
                            # (user_id, week_number, game_id) unique
                            # constraint) instead of delete-then-insert-in-
                            # a-loop -- the old order deleted the player's
                            # existing picks FIRST, so a failure partway
                            # through the insert loop could leave them with
                            # fewer picks on file than before, with nothing
                            # to roll back. A single upsert writes all of
                            # them or none of them; stale rows for any game
                            # no longer in this payload are cleaned up only
                            # after it succeeds.
                            new_game_ids = [p.get("game_id") for p in payload]
                            # Grade immediately against any game that's
                            # already final -- same reasoning as manual
                            # pick entry (see grade_pick_vs_final_game's
                            # docstring): approving an exception writes
                            # straight to picks too, so without this an
                            # approval touching an already-decided game
                            # (or changing which team a graded pick on one
                            # picked) would leave it ungraded, or stale,
                            # until someone happened to re-run "Grade This
                            # Week" for that week.
                            _games_by_id = {
                                g["game_id"]: g
                                for g in (supabase.table("games").select("*").in_("game_id", new_game_ids).execute().data or [])
                            } if new_game_ids else {}
                            # This exception's OWN season's grading method,
                            # not necessarily today's current season -- see
                            # the season_id note just below.
                            _season_row = supabase.table("seasons").select("grading_method").eq("id", exc.get("season_id")).maybe_single().execute().data or {}
                            _grading_method = _season_row.get("grading_method", "spread")

                            # Tagged with the EXCEPTION's own season_id, not
                            # necessarily "whatever season is current right
                            # now" -- an admin could in principle be clearing
                            # out a straggler exception from a season that's
                            # already ended, and the picks it writes/deletes
                            # must stay scoped to that exception's own
                            # season, not wherever is_current has moved on to.
                            # Every row below gets the same set of keys
                            # (result/margin included, as None when a game
                            # isn't final yet) -- a batch upsert like this
                            # one is a single request for every row at
                            # once, and PostgREST needs every object in it
                            # to share the same columns.
                            upsert_payload = []
                            for p in payload:
                                _pick_row = {
                                    "user_id": exc["user_id"], "username": exc.get("username"),
                                    "week_number": exc["week_number"], "game_id": p.get("game_id"),
                                    "selected_team": p.get("selected_team"),
                                    "spread_at_pick": p.get("spread_at_pick", ""),
                                    "season_id": exc.get("season_id"),
                                    "result": None, "margin": None,
                                }
                                _game = _games_by_id.get(p.get("game_id"))
                                if _game and _game.get("status") == "final":
                                    _result, _margin = grade_pick_vs_final_game(_pick_row, _game, _grading_method)
                                    if _result is not None:
                                        _pick_row["result"] = _result
                                        _pick_row["margin"] = _margin
                                upsert_payload.append(_pick_row)
                            supabase.table("picks").upsert(upsert_payload, on_conflict="user_id,week_number,game_id").execute()
                            delete_query = (
                                supabase.table("picks").delete()
                                .eq("user_id", exc["user_id"]).eq("week_number", exc["week_number"])
                                .eq("season_id", exc.get("season_id"))
                            )
                            if new_game_ids:
                                delete_query = delete_query.not_.in_("game_id", new_game_ids)
                            delete_query.execute()
                        supabase.table("pick_lock_exceptions").update({
                            "status": "approved",
                            "reviewed_by": user_id,
                            "reviewed_at": datetime.now(timezone.utc).isoformat(),
                        }).eq("id", exc["id"]).execute()
                        st.success("Approved -- picks saved and the player has been notified.")
                        st.rerun()

                if st.session_state.get(f"denying_exc_{exc['id']}"):
                    st.write("---")
                    exc_denial_reason = st.text_area(
                        "Reason (optional) -- shown to the player who requested this",
                        key=f"deny_exc_reason_{exc['id']}", height=80,
                    )
                    col_deny_confirm, col_deny_cancel = st.columns(2)
                    with col_deny_confirm:
                        if st.button("Confirm Deny", key=f"deny_exc_confirm_{exc['id']}", type="primary"):
                            supabase.table("pick_lock_exceptions").update({
                                "status": "denied",
                                "reviewed_by": user_id,
                                "reviewed_at": datetime.now(timezone.utc).isoformat(),
                                "denial_reason": exc_denial_reason.strip() or None,
                            }).eq("id", exc["id"]).execute()
                            st.session_state[f"denying_exc_{exc['id']}"] = False
                            st.success("Denied -- the player has been notified.")
                            st.rerun()
                    with col_deny_cancel:
                        if st.button("Cancel", key=f"deny_exc_cancel_{exc['id']}"):
                            st.session_state[f"denying_exc_{exc['id']}"] = False
                            st.rerun()

    st.divider()

    # 6b. VIEW SUBMITTED PICKS
    st.subheader("📋 Submitted Picks")
    view_week = section_week_selector("view_week_picks", active_week, "Week to view picks for:")

    _season_id_view = get_current_season_id()
    picks_rows = supabase.table("picks").select("*").eq("week_number", view_week).eq("season_id", _season_id_view).execute().data
    games_rows = supabase.table("games").select(
        "game_id, display_text, favorite_team, underdog_team, favorite_team_home, "
        "underdog_team_home, spread_value, kickoff_time, league, status, home_score, away_score"
    ).eq("week_number", view_week).eq("season_id", _season_id_view).execute().data
    game_lookup = {g["game_id"]: g for g in games_rows}
    pick_numbers_map = compute_game_numbers(games_rows)

    # Score column: games already graded use the score grading saved on the
    # game row (no ESPN call needed); anything still not-final gets looked up
    # live, same source app.py's picks page uses, so an in-progress game shows
    # the current score here too.
    _pending_score_games = [g for g in games_rows if g.get("status") != "final"]
    _live_scores_for_picks = fetch_live_scores_for_picks(_pending_score_games)

    def _score_label_for_game(g):
        gid = g.get("game_id")
        live = _live_scores_for_picks.get(gid)
        if live and live.get("state") in ("in", "post"):
            h, a = live["home_score"], live["away_score"]
            if live.get("completed") or live.get("state") == "post":
                return f"{a}-{h} (FINAL)"
            clock = live.get("clock") or ""
            return f"{a}-{h}" + (f" ({clock})" if clock else " (LIVE)")
        if g.get("status") == "final" and g.get("home_score") is not None and g.get("away_score") is not None:
            return f"{g['away_score']}-{g['home_score']} (FINAL)"
        return "—"

    score_label_map = {g["game_id"]: _score_label_for_game(g) for g in games_rows}

    all_players_rows = get_league_players(CURRENT_LEAGUE_ID)
    total_players = len(all_players_rows)
    full_name_by_username = {p["username"]: p.get("full_name") for p in all_players_rows}

    # Submission time (admin-only, per the "when were picks submitted" request) --
    # sourced from pick_submissions, one row per full submit/resubmit event, so
    # a player who resubmitted has several rows and we want their latest one.
    submission_rows = supabase.table("pick_submissions").select("username, created_at").eq("week_number", view_week).eq("season_id", _season_id_view).execute().data or []
    submitted_at_by_username = {}
    for _row in submission_rows:
        _uname = _row.get("username")
        _ts = _row.get("created_at")
        if not _uname or not _ts:
            continue
        _dt = datetime.fromisoformat(_ts.replace("Z", "+00:00"))
        if _uname not in submitted_at_by_username or _dt > submitted_at_by_username[_uname]:
            submitted_at_by_username[_uname] = _dt

    def _format_submitted_at(dt):
        if not dt:
            return None
        return dt.astimezone(ZoneInfo("America/New_York")).strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")

    picks_per_username = {}
    for p in picks_rows:
        uname = p.get("username", "Unknown")
        picks_per_username[uname] = picks_per_username.get(uname, 0) + 1

    _req_view = required_pick_count(games_rows)
    submitted_count = len(picks_per_username)
    complete_count = sum(1 for n in picks_per_username.values() if n == _req_view)
    not_started_count = total_players - submitted_count

    col_total, col_submitted, col_complete, col_not_started = st.columns(4)
    col_total.metric("Total Players", total_players)
    col_submitted.metric("Submitted (any)", submitted_count)
    col_complete.metric(f"Complete ({_req_view}/{_req_view})", complete_count)
    col_not_started.metric("Not Started", not_started_count)

    def status_for(n):
        if n == 0:
            return "❌ Not Started"
        if n == _req_view:
            return "✅ Complete"
        return f"⏳ {n}/{_req_view}"

    roster_status = pd.DataFrame([
        {
            "Player": p["username"],
            "Real Name": p.get("full_name") or "—",
            "Picks Submitted": picks_per_username.get(p["username"], 0),
            "Status": status_for(picks_per_username.get(p["username"], 0)),
            "Submitted At": _format_submitted_at(submitted_at_by_username.get(p["username"])) or "—",
        }
        for p in all_players_rows
    ]).sort_values("Player").reset_index(drop=True)
    st.dataframe(roster_status, use_container_width=True, hide_index=True)

    if not picks_rows:
        st.info(f"No picks submitted yet for Week {view_week}.")
    else:
        display_rows = []
        for p in picks_rows:
            g = game_lookup.get(p["game_id"], {})
            nums = pick_numbers_map.get(p["game_id"], {})
            is_fav = p.get("selected_team") == g.get("favorite_team")
            pick_num = nums.get("fav_num") if is_fav else nums.get("und_num")
            result_val = p.get("result")
            if result_val == "win":
                result_label = "✅ Correct"
            elif result_val == "loss":
                result_label = "❌ Incorrect"
            else:
                result_label = "⏳ Pending"
            display_rows.append({
                "Player": p.get("username", "Unknown"),
                "#": pick_num,
                "Matchup": g.get("display_text", p["game_id"]),
                "Pick": p.get("selected_team"),
                "Spread": g.get("spread_value", ""),
                "Score": score_label_map.get(p["game_id"], "—"),
                "Result": result_label,
            })
        df_picks_view = pd.DataFrame(display_rows)

        players = sorted(df_picks_view["Player"].unique())
        selected_player = st.selectbox("View picks for:", ["— Select a player —"] + players, key="selected_picks_player")

        if selected_player == "— Select a player —":
            st.info("Select a player above to see their picks.")
        else:
            selected_real_name = full_name_by_username.get(selected_player)
            selected_submitted_at = _format_submitted_at(submitted_at_by_username.get(selected_player))
            st.caption(
                (f"Real name: {selected_real_name}" if selected_real_name else "Real name: not on file")
                + " · "
                + (f"Submitted: {selected_submitted_at}" if selected_submitted_at else "Submitted: not yet submitted")
            )

            player_df = df_picks_view[df_picks_view["Player"] == selected_player].sort_values("#")

            # Result comes straight from picks.result, which grading (manual or
            # the grade-games cron job) already sets to "win"/"loss" per pick --
            # no extra query needed, and it stays in sync with the picks page's
            # own ✅ covered indicator automatically.
            def _highlight_pick_result(row):
                # Pin an explicit text color alongside the background --
                # otherwise Streamlit's dark-theme light-gray text is nearly
                # invisible on these light backgrounds.
                if row["Result"] == "✅ Correct":
                    return ["background-color: #1e6b2e; color: #ffffff"] * len(row)
                if row["Result"] == "❌ Incorrect":
                    return ["background-color: #8a1f1f; color: #ffffff"] * len(row)
                return [""] * len(row)

            styled_player_df = player_df.drop(columns=["Player"]).style.apply(_highlight_pick_result, axis=1)
            st.dataframe(styled_player_df, use_container_width=True, hide_index=True)

            user_id_by_username = {p["username"]: p["user_id"] for p in picks_rows}

            if st.button(f"🗑️ Remove {selected_player}'s picks for Week {view_week}", key="remove_picks_btn"):
                st.session_state.pending_removal = {
                    "week": view_week,
                    "player": selected_player,
                    "user_id": user_id_by_username.get(selected_player),
                    "season_id": _season_id_view,
                }
                st.rerun()

    # Checked every rerun so the dialog's own buttons get a chance to be detected as clicked.
    if st.session_state.get("pending_removal"):
        confirm_removal(st.session_state.pending_removal)

    st.write("---")
    with st.expander("🔒 Pick Lock", expanded=False):
        # 6a. ADMIN PICK LOCK -- freezes picks for a week from writing straight to
        # the real picks table as of a specific time, independent of each game's
        # own kickoff-time lock (which still always applies on top of this). A
        # locked-out player isn't blocked outright -- their picks are saved
        # pending instead (see app.py's queue_picks_pending / picks.js's
        # queuePendingPicks) -- approving/denying it here is what actually
        # commits them (or not) -- see pick_lock_exceptions below.
        lock_week = section_week_selector("pick_lock", active_week, "Week to manage the lock for:")

        try:
            _lock_row = supabase.table("week_pick_locks").select("*").eq("week_number", lock_week).eq("season_id", get_current_season_id()).maybe_single().execute().data
        except Exception:
            _lock_row = None

        if _lock_row and _lock_row.get("lock_at"):
            _lock_at_dt = datetime.fromisoformat(_lock_row["lock_at"].replace("Z", "+00:00"))
            _lock_at_est = _lock_at_dt.astimezone(ZoneInfo("America/New_York"))
            _lock_at_str = _lock_at_est.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            _is_locked_now = datetime.now(timezone.utc) >= _lock_at_dt
            if _is_locked_now:
                st.error(f"🔒 Locked as of {_lock_at_str} -- picks are frozen for everyone except approved exceptions.")
            else:
                st.info(f"⏳ Scheduled to lock at {_lock_at_str} (not locked yet).")
            if st.button("Remove lock", key=f"remove_pick_lock_{lock_week}"):
                supabase.table("week_pick_locks").delete().eq("week_number", lock_week).eq("season_id", get_current_season_id()).execute()
                st.success("Lock removed.")
                st.rerun()
        else:
            st.caption("No lock set for this week -- picks can be submitted/changed freely (subject to each game's own kickoff time).")

        st.markdown("**Set / change the lock time:**")
        _default_lock_dt = datetime.now(ZoneInfo("America/New_York")) + timedelta(days=1)
        col_lock_date, col_lock_time = st.columns(2)
        with col_lock_date:
            new_lock_date = st.date_input("Lock date", value=_default_lock_dt.date(), key=f"pick_lock_date_{lock_week}")
        with col_lock_time:
            new_lock_time = st.time_input("Lock time", value=_default_lock_dt.time().replace(second=0, microsecond=0), key=f"pick_lock_time_{lock_week}")
        st.caption("Eastern time. Once this time passes, nobody can submit or change picks for this week unless you approve an exception below.")
        if st.button("🔒 Set lock", key=f"set_pick_lock_{lock_week}", type="primary"):
            lock_local = datetime.combine(new_lock_date, new_lock_time).replace(tzinfo=ZoneInfo("America/New_York"))
            lock_utc = lock_local.astimezone(timezone.utc)
            supabase.table("week_pick_locks").delete().eq("week_number", lock_week).eq("season_id", get_current_season_id()).execute()
            supabase.table("week_pick_locks").insert({
                "week_number": lock_week, "lock_at": lock_utc.isoformat(), "set_by": user_id,
                "season_id": get_current_season_id(),
            }).execute()
            _confirm_str = lock_utc.astimezone(ZoneInfo("America/New_York")).strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            st.success(f"Picks for Week {lock_week} will lock at {_confirm_str}.")
            st.rerun()

    st.write("---")
    with st.expander("🔒📈 Spread Lock", expanded=False):

        # 6b. SPREAD LOCK -- a separate freeze from Pick Lock above. Pick Lock
        # stops PLAYERS from submitting; this stops the NUMBER they're picking
        # against from moving, by blocking any further re-pull or manual edit
        # of spread_value for this week once the chosen time passes (see the
        # guards in run_espn_sync and the manual spread-edit tool above). The
        # actual freeze happens on the lock-spreads cron's schedule, not the
        # instant this page loads -- see that function's README.
        spread_lock_week = section_week_selector("spread_lock", active_week, "Week to manage the lock for:")

        try:
            _spread_lock_row = supabase.table("week_spread_locks").select("*").eq("week_number", spread_lock_week).eq("season_id", get_current_season_id()).maybe_single().execute().data
        except Exception:
            _spread_lock_row = None

        if _spread_lock_row and _spread_lock_row.get("lock_at"):
            _spread_lock_at_dt = datetime.fromisoformat(_spread_lock_row["lock_at"].replace("Z", "+00:00"))
            _spread_lock_at_est = _spread_lock_at_dt.astimezone(ZoneInfo("America/New_York"))
            _spread_lock_at_str = _spread_lock_at_est.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            if _spread_lock_row.get("locked_at"):
                st.error(f"🔒 Locked as of {_spread_lock_at_str} -- this week's spreads are frozen; re-pulling or editing them is blocked.")
            else:
                st.info(f"⏳ Scheduled to lock at {_spread_lock_at_str} (not locked yet). Until then, re-pulling this week still updates the spread.")
            if st.button("Remove lock", key=f"remove_spread_lock_{spread_lock_week}"):
                supabase.table("week_spread_locks").delete().eq("week_number", spread_lock_week).eq("season_id", get_current_season_id()).execute()
                if _spread_lock_row.get("locked_at"):
                    supabase.table("games").update({"spread_locked_at": None}).eq("week_number", spread_lock_week).eq("season_id", get_current_season_id()).execute()
                st.success("Spread lock removed.")
                st.rerun()
        else:
            st.caption("No spread lock set for this week -- re-pulling or editing a game's spread still updates what everyone sees, same as always.")

        st.markdown("**Set / change the spread lock time:**")
        _default_spread_lock_dt = datetime.now(ZoneInfo("America/New_York")) + timedelta(days=1)
        col_spread_lock_date, col_spread_lock_time = st.columns(2)
        with col_spread_lock_date:
            new_spread_lock_date = st.date_input("Lock date", value=_default_spread_lock_dt.date(), key=f"spread_lock_date_{spread_lock_week}")
        with col_spread_lock_time:
            new_spread_lock_time = st.time_input("Lock time", value=_default_spread_lock_dt.time().replace(second=0, microsecond=0), key=f"spread_lock_time_{spread_lock_week}")
        st.caption(
            "Eastern time. Once this time passes, this week's games keep whatever spread they have at that "
            "moment -- re-pulling or manually editing the spread is blocked from then on, and any picks "
            "already submitted for this week are updated to match so everyone grades against the same number."
        )
        if st.button("🔒 Set spread lock", key=f"set_spread_lock_{spread_lock_week}", type="primary"):
            spread_lock_local = datetime.combine(new_spread_lock_date, new_spread_lock_time).replace(tzinfo=ZoneInfo("America/New_York"))
            spread_lock_utc = spread_lock_local.astimezone(timezone.utc)
            supabase.table("week_spread_locks").delete().eq("week_number", spread_lock_week).eq("season_id", get_current_season_id()).execute()
            supabase.table("week_spread_locks").insert({
                "week_number": spread_lock_week, "lock_at": spread_lock_utc.isoformat(), "set_by": user_id,
                "season_id": get_current_season_id(),
            }).execute()
            _spread_confirm_str = spread_lock_utc.astimezone(ZoneInfo("America/New_York")).strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            st.success(f"Week {spread_lock_week}'s spreads will lock at {_spread_confirm_str}.")
            st.rerun()

    st.write("---")
    with st.expander("📢 League Notice", expanded=False):

        # 6c. LEAGUE NOTICE -- an admin-postable message that shows to every
        # player in THIS league on their next app open, until they tap to
        # acknowledge it (see docs/js/app.js's checkAdminNotices/showNoticeModal
        # and app.py's matching dialog). One active notice at a time per league
        # -- posting a new one deactivates whatever was up before (active=False,
        # not deleted, so the message stays around for history) and inserts a
        # fresh row; since acknowledgment is tracked per notice ID, a player who
        # already acked the old one still gets shown the new one.

        try:
            _league_notice_row = supabase.table("admin_notices").select("*") \
                .eq("league_id", CURRENT_LEAGUE_ID).eq("active", True) \
                .order("created_at", desc=True).limit(1).maybe_single().execute().data
        except Exception:
            _league_notice_row = None

        if _league_notice_row:
            _ln_dt = datetime.fromisoformat(_league_notice_row["created_at"].replace("Z", "+00:00"))
            _ln_est = _ln_dt.astimezone(ZoneInfo("America/New_York"))
            _ln_str = _ln_est.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            st.info(f"📢 Posted {_ln_str}: \"{md_hard_breaks(_league_notice_row['message'])}\"")
            if st.button("Remove notice", key="remove_league_notice"):
                supabase.table("admin_notices").update({"active": False}).eq("id", _league_notice_row["id"]).execute()
                st.success("Notice removed.")
                st.rerun()
        else:
            st.caption("No notice currently posted for this league.")

        st.markdown("**Post / change the notice:**")
        new_league_notice_msg = st.text_area(
            "Message", key="league_notice_text",
            value=_league_notice_row["message"] if _league_notice_row else "",
        )
        st.caption(
            "Posting replaces any notice currently up for this league. Players who already "
            "acknowledged the old one will see the new one fresh."
        )
        if st.button("📢 Post Notice", key="post_league_notice", type="primary"):
            if not new_league_notice_msg.strip():
                st.error("Message can't be empty.")
            else:
                supabase.table("admin_notices").update({"active": False}) \
                    .eq("league_id", CURRENT_LEAGUE_ID).eq("active", True).execute()
                supabase.table("admin_notices").insert({
                    "league_id": CURRENT_LEAGUE_ID, "message": new_league_notice_msg.strip(), "created_by": user_id,
                }).execute()
                st.success("Notice posted.")
                st.rerun()

    st.write("---")
    with st.expander("🎯 Tiebreaker Games", expanded=False):

        # 6d. TIEBREAKER GAMES -- each tiebreaker method that needs a
        # designated game (score_guess and exact_score_guess) gets its OWN
        # row in season_tiebreaker_games, keyed by (season_id, method) --
        # so a league can have the combined-score guess decided by one
        # game and the exact-team-scores guess decided by a completely
        # different one. Only relevant if this league's tiebreaker chain
        # (set in the Leagues tab's Edit League panel) actually includes
        # that method. Per-season (not per-league) since the actual games
        # -- usually bowl games or a championship -- often aren't known
        # until partway through the season.
        st.caption(
            "Each method below can point at a different game if you want -- set them independently. "
            "Players guess that game's score (combined, exact team scores, or both, depending on which "
            "methods are set here) and the closest guess wins among players still tied once the season ends."
        )

        _tb_season_id = get_current_season_id()
        _tb_games = (
            supabase.table("games").select("id, display_text, week_number, kickoff_time")
            .eq("season_id", _tb_season_id).order("week_number").order("kickoff_time").execute().data or []
        )
        _tb_games_by_id = {g["id"]: g for g in _tb_games}
        _tb_configured_rows = (
            supabase.table("season_tiebreaker_games").select("method, game_id, guess_deadline")
            .eq("season_id", _tb_season_id).execute().data or []
        )
        _tb_configured_by_method = {r["method"]: r for r in _tb_configured_rows}

        _tb_method_specs = [
            ("score_guess", "🎯 Score-Guess Game (combined total)"),
            ("exact_score_guess", "🔢 Exact Team Scores Game"),
        ]
        for _tb_i, (_tb_method, _tb_method_label) in enumerate(_tb_method_specs):
            if _tb_i > 0:
                st.write("")
            st.markdown(f"**{_tb_method_label}**")
            _tb_row = _tb_configured_by_method.get(_tb_method)
            _tb_current_game = _tb_games_by_id.get(_tb_row["game_id"]) if _tb_row else None

            if _tb_current_game:
                _tb_deadline_str = "no deadline set"
                if _tb_row.get("guess_deadline"):
                    _tb_deadline_dt = datetime.fromisoformat(_tb_row["guess_deadline"].replace("Z", "+00:00"))
                    _tb_deadline_est = _tb_deadline_dt.astimezone(ZoneInfo("America/New_York"))
                    _tb_deadline_str = _tb_deadline_est.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
                st.info(f"Week {_tb_current_game['week_number']}: **{_tb_current_game['display_text']}** — guesses close {_tb_deadline_str}")
                if st.button(f"Remove {_tb_method_label}", key=f"remove_tiebreaker_game_{_tb_method}"):
                    supabase.rpc("remove_season_tiebreaker_game", {"p_season_id": _tb_season_id, "p_method": _tb_method}).execute()
                    st.success("Tiebreaker game removed (any guesses already submitted for this method were cleared too).")
                    st.rerun()
            else:
                st.caption("No game set for this method yet.")

            if not _tb_games:
                st.caption("No games exist for this season yet — add games before setting a tiebreaker game.")
            else:
                _tb_default_index = next(
                    (i for i, g in enumerate(_tb_games) if _tb_row and g["id"] == _tb_row.get("game_id")), 0
                )
                _tb_picked_game = st.selectbox(
                    "Which game:", options=_tb_games,
                    index=_tb_default_index,
                    format_func=lambda g: f"Week {g['week_number']}: {g['display_text']}",
                    key=f"tiebreaker_game_select_{_tb_season_id}_{_tb_method}",
                )
                _tb_default_deadline_dt = datetime.now(ZoneInfo("America/New_York")) + timedelta(days=1)
                if _tb_row and _tb_row.get("guess_deadline"):
                    _tb_default_deadline_dt = datetime.fromisoformat(
                        _tb_row["guess_deadline"].replace("Z", "+00:00")
                    ).astimezone(ZoneInfo("America/New_York"))
                col_tb_date, col_tb_time = st.columns(2)
                with col_tb_date:
                    _tb_deadline_date = st.date_input("Deadline date", value=_tb_default_deadline_dt.date(), key=f"tiebreaker_deadline_date_{_tb_season_id}_{_tb_method}")
                with col_tb_time:
                    _tb_deadline_time = st.time_input(
                        "Deadline time", value=_tb_default_deadline_dt.time().replace(second=0, microsecond=0),
                        key=f"tiebreaker_deadline_time_{_tb_season_id}_{_tb_method}",
                    )
                st.caption("Eastern time. Players can submit or change their guess any time before this.")
                if st.button(f"Set {_tb_method_label}", key=f"set_tiebreaker_game_{_tb_method}", type="primary"):
                    _tb_deadline_local = datetime.combine(_tb_deadline_date, _tb_deadline_time).replace(tzinfo=ZoneInfo("America/New_York"))
                    _tb_deadline_utc = _tb_deadline_local.astimezone(timezone.utc)
                    try:
                        supabase.rpc("set_season_tiebreaker_game", {
                            "p_season_id": _tb_season_id,
                            "p_method": _tb_method,
                            "p_game_id": _tb_picked_game["id"],
                            "p_deadline": _tb_deadline_utc.isoformat(),
                        }).execute()
                        st.success("Tiebreaker game set.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Database error: {e}")

    st.write("---")


    # 12. MANUALLY ENTER PICKS FOR A PLAYER (BY NUMBER)
    st.subheader("✍️ Manually Enter Picks for a Player")
    st.caption("For anyone who sent you picks by text instead of using the app -- enter the numbers they gave you.")

    manual_pick_week = section_week_selector("manual_pick_week", active_week)

    players_roster = get_league_players(CURRENT_LEAGUE_ID)
    if not players_roster:
        st.info("No players found yet -- add one above, or have them log in once.")
    else:
        player_options = {p["username"]: p["id"] for p in players_roster}
        selected_manual_player = st.selectbox(
            "Player:", ["— Select a player —"] + sorted(player_options.keys()), key="manual_pick_player"
        )
        if selected_manual_player == "— Select a player —":
            st.info("Select a player above to enter picks for them.")
        else:
            selected_manual_user_id = player_options[selected_manual_player]

            week_games_for_manual = supabase.table("games").select("*").eq("week_number", manual_pick_week).eq("season_id", get_current_season_id()).execute().data

            if not week_games_for_manual:
                st.info(f"No games loaded for Week {manual_pick_week} yet.")
            else:
                numbers_map_manual = compute_game_numbers(week_games_for_manual)
                games_by_id_manual = {g["game_id"]: g for g in week_games_for_manual}

                # number -> which game/team that number refers to, same odd/even scheme as the exports
                number_lookup = {}
                for g in week_games_for_manual:
                    nums = numbers_map_manual.get(g["game_id"], {})
                    number_lookup[nums["fav_num"]] = {"game_id": g["game_id"], "team": g.get("favorite_team", "")}
                    number_lookup[nums["und_num"]] = {"game_id": g["game_id"], "team": g.get("underdog_team", "")}

                with st.expander(f"See all game numbers for Week {manual_pick_week}"):
                    ref_rows = [
                        {
                            "#": num,
                            "Team": info["team"],
                            "Matchup": games_by_id_manual[info["game_id"]].get("display_text", ""),
                            "Spread": games_by_id_manual[info["game_id"]].get("spread_value", ""),
                        }
                        for num, info in sorted(number_lookup.items())
                    ]
                    st.dataframe(ref_rows, use_container_width=True, hide_index=True)

                existing_manual_picks = supabase.table("picks").select("*") \
                    .eq("user_id", selected_manual_user_id).eq("week_number", manual_pick_week).eq("season_id", get_current_season_id()).execute().data

                existing_numbers = []
                for pk in existing_manual_picks:
                    g = games_by_id_manual.get(pk["game_id"])
                    if not g:
                        continue
                    nums = numbers_map_manual.get(pk["game_id"], {})
                    is_fav = pk["selected_team"] == g.get("favorite_team")
                    num = nums.get("fav_num") if is_fav else nums.get("und_num")
                    if num is not None:
                        existing_numbers.append(num)
                existing_numbers.sort()

                if existing_manual_picks:
                    st.caption(f"{selected_manual_player} already has {len(existing_manual_picks)} pick(s) on file for Week {manual_pick_week} -- pre-filled below.")

                _req_manual = required_pick_count(week_games_for_manual)
                numbers_input = st.text_input(
                    f"Enter their {_req_manual} picks by number, comma-separated (e.g. 3,5,11,13,41,45,144):",
                    value=",".join(str(n) for n in existing_numbers),
                    key="manual_pick_numbers_input",
                )

                if st.button(f"Save Picks for {selected_manual_player}", type="primary", key="save_manual_picks"):
                    raw_parts = [p.strip() for p in numbers_input.split(",") if p.strip()]
                    try:
                        entered_numbers = [int(p) for p in raw_parts]
                    except ValueError:
                        entered_numbers = None
                        st.error("Please enter numbers only, separated by commas.")

                    if entered_numbers is not None:
                        invalid_numbers = sorted({n for n in entered_numbers if n not in number_lookup})
                        duplicate_numbers = sorted({n for n in entered_numbers if entered_numbers.count(n) > 1})

                        if invalid_numbers:
                            st.error(f"These numbers don't match any game this week: {invalid_numbers}")
                        elif duplicate_numbers:
                            st.error(f"These numbers were entered more than once: {duplicate_numbers}")
                        elif len(entered_numbers) != _req_manual:
                            st.error(f"You entered {len(entered_numbers)} number(s) -- exactly {_req_manual} are required.")
                        else:
                            preview_rows = [
                                {
                                    "#": n, "Team": number_lookup[n]["team"],
                                    "Matchup": games_by_id_manual[number_lookup[n]["game_id"]].get("display_text", ""),
                                    "Spread": games_by_id_manual[number_lookup[n]["game_id"]].get("spread_value", ""),
                                }
                                for n in sorted(entered_numbers)
                            ]
                            resolved = [
                                {
                                    "game_id": number_lookup[n]["game_id"],
                                    "team": number_lookup[n]["team"],
                                    "spread": games_by_id_manual[number_lookup[n]["game_id"]].get("spread_value", ""),
                                }
                                for n in entered_numbers
                            ]
                            st.session_state.pending_manual_picks_save = {
                                "week": manual_pick_week,
                                "player": selected_manual_player,
                                "user_id": selected_manual_user_id,
                                "preview_rows": preview_rows,
                                "resolved": resolved,
                            }
                            st.rerun()

    if st.session_state.get("pending_manual_picks_save"):
        confirm_manual_picks_save(st.session_state.pending_manual_picks_save)

    st.write("---")


with tab_grading:
    # 8. GRADE FINISHED GAMES
    st.subheader("🏁 Grade Finished Games")
    grade_week_num = section_week_selector("grade_week", active_week, "Week to grade:")

    if st.button("🔄 Refresh Scores & Grade", type="primary"):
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

                espn_scores = {}  # game_id -> {"state": ..., "home_score": ..., "away_score": ...}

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
                    # IMPORTANT: bucket by the game's Eastern calendar date, not its
                    # raw UTC date -- ESPN's own "dates" param buckets a night game
                    # (e.g. an 8:15pm ET kickoff, already past midnight UTC) under
                    # the Eastern date, so a bare .strftime() on a UTC-aware
                    # datetime lands one day late and silently never finds
                    # primetime games at all.
                    unique_dates = sorted({d.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d") for d in kickoff_dates})
                    league_had_error = False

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
                                league_had_error = True
                                continue
                            data = resp.json()
                            time_module.sleep(2)  # same rate-limit courtesy as the sync
                        except Exception as e:
                            st.warning(f"{league_name} score refresh error for {date_str}: {e}")
                            league_had_error = True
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

                            # Team names alongside the score -- not just cosmetic,
                            # see the fav_is_home re-derivation in the grading loop
                            # below for why this matters.
                            espn_scores[gid] = {
                                "state": state,
                                "home_score": home_score,
                                "away_score": away_score,
                                "home_team": home_node.get("team", {}).get("displayName"),
                                "away_team": away_node.get("team", {}).get("displayName"),
                            }

                    if not league_had_error and unique_dates:
                        st.caption(f"{league_name}: pulled scores for {', '.join(unique_dates)}.")

                # Safety net for a game that got moved to a different day
                # (weather, travel, whatever) -- the date-bucketed scoreboard
                # pull above only ever looks at each game's ORIGINALLY
                # SCHEDULED date, so a reschedule silently never shows up as
                # final no matter how many times this is re-run (this bit a
                # real Ole Miss @ Oklahoma game that moved from Saturday to
                # Sunday). Any game whose recorded kickoff is well in the
                # past -- long enough that it would have finished by now if
                # it had actually kicked off then -- but still isn't "post"
                # gets one direct, date-independent lookup by its own ESPN
                # event id instead of a date bucket.
                summary_url_map = {
                    "NFL": "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl/summary",
                    "CFB": "https://site.web.api.espn.com/apis/site/v2/sports/football/college-football/summary",
                }
                now_utc = datetime.now(timezone.utc)
                corrected_kickoffs = {}  # game_id -> new ISO kickoff_time, when ESPN's own record moved

                for g in games_in_week:
                    if g.get("status") == "final":
                        continue
                    live = espn_scores.get(g["game_id"])
                    if live and live["state"] == "post":
                        continue  # already resolved by the normal date-bucketed pass above

                    try:
                        kickoff_dt = datetime.fromisoformat(g["kickoff_time"].replace("Z", "+00:00"))
                    except (ValueError, AttributeError, TypeError):
                        continue
                    if now_utc - kickoff_dt < timedelta(hours=4):
                        continue  # genuinely still in progress or hasn't started -- not a reschedule case

                    summary_url = summary_url_map.get(g["league"])
                    if not summary_url:
                        continue
                    event_id = g["game_id"].replace("espn_", "", 1)

                    try:
                        resp = requests.get(summary_url, params={"event": event_id}, headers=headers, timeout=15)
                        time_module.sleep(2)  # same rate-limit courtesy as every other ESPN call here
                        if resp.status_code != 200:
                            continue
                        comp = (resp.json().get("header", {}).get("competitions") or [{}])[0]
                        state = comp.get("status", {}).get("type", {}).get("state", "pre")
                        if state != "post":
                            continue  # really hasn't been played yet, not a reschedule

                        competitors = comp.get("competitors", [])
                        home_node = next((c for c in competitors if c.get("homeAway") == "home"), {})
                        away_node = next((c for c in competitors if c.get("homeAway") == "away"), {})
                        home_score = int(home_node.get("score", 0) or 0)
                        away_score = int(away_node.get("score", 0) or 0)

                        espn_scores[g["game_id"]] = {
                            "state": "post",
                            "home_score": home_score,
                            "away_score": away_score,
                            "home_team": home_node.get("team", {}).get("displayName"),
                            "away_team": away_node.get("team", {}).get("displayName"),
                        }
                        new_date = comp.get("date")
                        if new_date and new_date != g.get("kickoff_time"):
                            corrected_kickoffs[g["game_id"]] = new_date
                            st.info(f"📅 {g.get('display_text', g['game_id'])} was rescheduled to a different day than originally synced -- corrected and graded.")
                    except Exception:
                        continue

                # Straight-up leagues (grading_method == "straight_up") ignore the
                # spread entirely -- whoever scored more just wins. Spread leagues
                # (the default, "spread") keep today's exact behavior untouched.
                _week_grading_method = (get_current_season() or {}).get("grading_method", "spread")

                graded_count = 0
                already_final_count = 0
                still_pending_count = 0

                # Batched instead of one request per game/pick: one select
                # up front for every pick on any game in this week (not one
                # per game), then every games/picks write this run collects
                # into a list and goes out as a couple of bulk calls at the
                # end. Grading a 15-20 game week used to mean 500+
                # sequential round-trips to Supabase (one per pick) -- this
                # cuts it to a small, constant number of requests no matter
                # how many players are in the league.
                all_game_ids_this_week = [g["game_id"] for g in games_in_week]
                picks_by_game_id = {}
                if all_game_ids_this_week:
                    all_week_picks = supabase.table("picks").select("*").in_("game_id", all_game_ids_this_week).execute().data or []
                    for p in all_week_picks:
                        picks_by_game_id.setdefault(p["game_id"], []).append(p)

                games_to_upsert = []
                picks_to_upsert = []
                caught_up_count = 0

                for g in games_in_week:
                    if g.get("status") == "final":
                        already_final_count += 1
                        # Catch-up: a pick can land on an already-final game
                        # with no result at all if it was written AFTER this
                        # game was graded -- e.g. an admin re-entering a
                        # manually-added player's picks (which deletes and
                        # re-inserts fresh rows, see confirm_manual_picks_save
                        # above), or an approved pick-change request. Both
                        # write straight to the picks table, and this loop
                        # otherwise never revisits a game once it's final, so
                        # an orphaned pick like that would stay ungraded
                        # forever no matter how many times "Grade This Week"
                        # gets clicked. Grade just those here using the
                        # game's own already-stored outcome -- no new ESPN
                        # call needed, since nothing about a final game's
                        # score changes after the fact.
                        orphaned = [p for p in picks_by_game_id.get(g["game_id"], []) if p.get("result") is None]
                        for p in orphaned:
                            cu_result, cu_margin = grade_pick_vs_final_game(p, g, _week_grading_method)
                            if cu_result is None:
                                continue
                            p_no_id = {k: v for k, v in p.items() if k != "id"}
                            picks_to_upsert.append({**p_no_id, "result": cu_result, "margin": cu_margin})
                            caught_up_count += 1
                        continue

                    live = espn_scores.get(g["game_id"])
                    if not live or live["state"] != "post":
                        still_pending_count += 1
                        continue

                    home_score, away_score = live["home_score"], live["away_score"]

                    # The stored spread is always relative to the FAVORITE (see nudge_off_whole_number),
                    # and every spread has been shifted off whole numbers, so a tie is not possible.
                    spread_num_str = (g.get("spread_value") or "").rsplit(" ", 1)[-1]
                    try:
                        spread_num = float(spread_num_str)
                    except ValueError:
                        spread_num = 0.0

                    # g.favorite_team_home is a one-time snapshot taken when this
                    # game was first imported during weekly setup, and nothing
                    # before grading ever revisits it. For a normal on-campus game
                    # that's fine -- home never changes mid-week. But for a
                    # neutral-site game (a conference championship, a bowl), ESPN
                    # can revise which side it calls "home" sometime between that
                    # import and kickoff -- confirmed happening for a Big Ten
                    # Championship game, which would have graded every pick on it
                    # backwards if left unchecked. Re-derive it fresh by matching
                    # THIS fetch's own team names against favorite_team/
                    # underdog_team, and only fall back to the stored flag when
                    # there's no name to check against.
                    fav_name = (g.get("favorite_team") or "").strip().lower()
                    und_name = (g.get("underdog_team") or "").strip().lower()
                    live_home_name = (live.get("home_team") or "").strip().lower()
                    live_away_name = (live.get("away_team") or "").strip().lower()
                    if live_home_name and live_home_name == fav_name:
                        fav_is_home = True
                    elif live_home_name and live_home_name == und_name:
                        fav_is_home = False
                    elif live_away_name and live_away_name == fav_name:
                        fav_is_home = False
                    elif live_away_name and live_away_name == und_name:
                        fav_is_home = True
                    else:
                        fav_is_home = bool(g.get("favorite_team_home"))

                    fav_score = home_score if fav_is_home else away_score
                    und_score = away_score if fav_is_home else home_score

                    if _week_grading_method == "straight_up":
                        margin = fav_score - und_score
                    else:
                        margin = (fav_score + spread_num) - und_score
                    winning_team = g.get("favorite_team") if margin > 0 else g.get("underdog_team")

                    # Spread the full existing row in, not just the changed fields --
                    # Postgres validates NOT NULL on every column of the attempted
                    # INSERT side of an upsert even when ON CONFLICT ends up doing
                    # an UPDATE instead, so a partial payload here (e.g. missing
                    # game_id) would fail the whole batch.
                    # g, stripped of "id" -- games.id is a GENERATED
                    # ALWAYS identity column, so Postgres rejects any
                    # upsert whose INSERT side names it explicitly (even
                    # though the ON CONFLICT path would only ever UPDATE
                    # an existing row). on_conflict="game_id" below
                    # targets the table's real natural key instead.
                    g_no_id = {k: v for k, v in g.items() if k != "id"}
                    games_to_upsert.append({
                        **g_no_id,
                        "status": "final",
                        "winning_team": winning_team,
                        "home_score": home_score,
                        "away_score": away_score,
                        # Self-heal: if this fresh name-match disagrees with what
                        # was stored at import time, correct it here so every
                        # later read of this game (the picks page before a live
                        # fetch loads, a PDF/export, next season's historical
                        # view) matches reality without anyone having to notice
                        # and fix it by hand.
                        **({"favorite_team_home": fav_is_home, "underdog_team_home": not fav_is_home}
                           if fav_is_home != bool(g.get("favorite_team_home")) else {}),
                        **({"kickoff_time": corrected_kickoffs[g["game_id"]]} if g["game_id"] in corrected_kickoffs else {}),
                    })

                    # Grade each pick against the spread IT actually saw, not necessarily
                    # today's spread_value -- protects anyone who picked before a re-sync.
                    for p in picks_by_game_id.get(g["game_id"], []):
                        if _week_grading_method == "straight_up":
                            pick_margin = fav_score - und_score
                        else:
                            locked_spread_str = (p.get("spread_at_pick") or g.get("spread_value") or "").rsplit(" ", 1)[-1]
                            try:
                                locked_spread_num = float(locked_spread_str)
                            except ValueError:
                                locked_spread_num = spread_num
                            pick_margin = (fav_score + locked_spread_num) - und_score
                        pick_winning_team = g.get("favorite_team") if pick_margin > 0 else g.get("underdog_team")

                        # picks.margin is signed from THIS PLAYER'S own
                        # perspective (positive = their pick beat the
                        # spread by that many points, negative = it
                        # missed by that many) -- not pick_margin itself,
                        # which is always relative to the favorite. Powers
                        # the cumulative-spread-margin season tiebreaker
                        # (see leagues.tiebreaker_rules); summing this
                        # column across a player's picks is exactly "total
                        # points beaten the spread by, all season."
                        picked_favorite = p.get("selected_team") == g.get("favorite_team")
                        player_margin = pick_margin if picked_favorite else -pick_margin

                        # Same identity-column fix as g_no_id above --
                        # picks.id is GENERATED ALWAYS too.
                        p_no_id = {k: v for k, v in p.items() if k != "id"}
                        picks_to_upsert.append({
                            **p_no_id,
                            "result": "win" if p.get("selected_team") == pick_winning_team else "loss",
                            "margin": player_margin,
                        })

                    graded_count += 1

                if games_to_upsert:
                    supabase.table("games").upsert(games_to_upsert, on_conflict="game_id").execute()
                if picks_to_upsert:
                    # Full rows (picks_by_game_id came from a select("*")
                    # a few lines up), not just the changed fields -- same
                    # NOT-NULL-on-every-INSERT-column reason games_to_upsert
                    # above spreads the full row in too.
                    supabase.table("picks").upsert(picks_to_upsert, on_conflict="user_id,week_number,game_id").execute()

            st.success(
                f"Graded {graded_count} newly-final game(s) for Week {grade_week_num}. "
                f"{already_final_count} were already graded, {still_pending_count} still in progress or not yet started."
                + (f" Also caught up {caught_up_count} pick(s) that had no result yet on an already-final game "
                   f"(e.g. a manually-added player's picks entered or corrected after grading)."
                   if caught_up_count else "")
            )

    st.write("---")

    # 8b. RECOMPUTE PICK MARGINS -- a one-time backfill tool, not something
    # that needs running after every grading pass: the grading loop above
    # (and the grade-games edge function) already write picks.margin going
    # forward for every pick they grade. This exists for picks graded
    # BEFORE that column existed, or any pick that's somehow missing it --
    # so turning the cumulative-spread-margin tiebreaker on mid-season
    # still works correctly for weeks already in the books, with no need
    # to re-grade them. Uses the exact same formula as the grading loop,
    # just reading each already-final game's own (self-healed) stored
    # favorite_team_home/scores instead of re-fetching ESPN.
    with st.expander("🔁 Recompute Pick Margins (rare -- backfill only)"):
        st.caption(
            "Backfills picks.margin for every graded pick in the current season, using the same "
            "formula the grading loop above uses going forward. Doesn't touch result (win/loss) -- "
            "only fills in margin. Safe to run any time, including repeatedly."
        )
        if st.button("Recompute margins for this season", key="recompute_pick_margins_btn"):
            _rpm_season_id = get_current_season_id()
            _rpm_games = supabase.table("games").select("*").eq("season_id", _rpm_season_id).eq("status", "final").execute().data or []
            _rpm_games_by_id = {g["game_id"]: g for g in _rpm_games}
            if not _rpm_games:
                st.info("No graded games in this season yet.")
            else:
                with st.spinner("Recomputing..."):
                    # Paginated, not a single unscoped select() -- Supabase's
                    # API caps an unfiltered select at 1000 rows, which would
                    # silently truncate a season with enough picks (same bug
                    # class as the old Leaderboard page query). See
                    # shared.py's fetch_all_rows.
                    _rpm_game_ids = list(_rpm_games_by_id.keys())
                    _rpm_picks = _shared_fetch_all_rows(
                        lambda: supabase.table("picks").select("*").in_("game_id", _rpm_game_ids)
                    )

                    _rpm_updates = []
                    for p in _rpm_picks:
                        g = _rpm_games_by_id.get(p["game_id"])
                        if not g or g.get("home_score") is None or g.get("away_score") is None:
                            continue
                        _rpm_spread_str = (p.get("spread_at_pick") or g.get("spread_value") or "").rsplit(" ", 1)[-1]
                        try:
                            _rpm_spread_num = float(_rpm_spread_str)
                        except ValueError:
                            _rpm_spread_num = 0.0
                        _rpm_fav_is_home = bool(g.get("favorite_team_home"))
                        _rpm_fav_score = g["home_score"] if _rpm_fav_is_home else g["away_score"]
                        _rpm_und_score = g["away_score"] if _rpm_fav_is_home else g["home_score"]
                        _rpm_pick_margin = (_rpm_fav_score + _rpm_spread_num) - _rpm_und_score
                        _rpm_picked_favorite = p.get("selected_team") == g.get("favorite_team")
                        _rpm_player_margin = _rpm_pick_margin if _rpm_picked_favorite else -_rpm_pick_margin
                        # Same identity-column fix as the grading loop above --
                        # picks.id is GENERATED ALWAYS, so "id" can't ride
                        # along in an upsert's INSERT side.
                        _rpm_p_no_id = {k: v for k, v in p.items() if k != "id"}
                        _rpm_updates.append({**_rpm_p_no_id, "margin": _rpm_player_margin})

                    if _rpm_updates:
                        # Chunked -- a single upsert call with a whole
                        # season's worth of picks at once risks the request
                        # body getting too large for a long season with a
                        # lot of players.
                        _rpm_chunk_size = 500
                        for i in range(0, len(_rpm_updates), _rpm_chunk_size):
                            supabase.table("picks").upsert(
                                _rpm_updates[i:i + _rpm_chunk_size], on_conflict="user_id,week_number,game_id"
                            ).execute()
                    st.success(f"Recomputed margin for {len(_rpm_updates)} graded pick(s).")

    st.write("---")


with tab_players:
    # 10a. PLAYER ROSTER -- Display Name is what everyone sees on picks, the
    # leaderboard, and chat; Real Name is collected at signup just so the
    # commissioner knows who's actually behind each display name (players
    # added manually, or who signed up before that existed, may not have one
    # on file). Folds in what used to be the separate "Rename a Player"
    # section -- table view by default, and an edit view where either field
    # can be fixed for any number of players at once, saved together.
    st.subheader("📇 Player Roster")
    st.caption("Display Name is what other players see everywhere; Real Name is for your reference only.")

    if st.session_state.get("roster_edit_done"):
        # Shown on the rerun AFTER a successful save, same pattern used
        # elsewhere on this page -- a success message followed immediately by
        # st.rerun() gets wiped out before it's ever seen otherwise.
        st.success(st.session_state.roster_edit_done)
        if st.button("OK", key="roster_edit_done_ok"):
            st.session_state.roster_edit_done = None
            st.rerun()
    else:
        roster_rows = get_league_players(CURRENT_LEAGUE_ID, order_by="username") or []
        if not roster_rows:
            st.info("No players yet.")
        else:
            edit_roster = st.checkbox("✏️ Edit players", key="edit_roster_names")

            if not edit_roster:
                st.dataframe(
                    [{"Display Name": p["username"], "Real Name": p.get("full_name") or "—"} for p in roster_rows],
                    use_container_width=True, hide_index=True,
                )
            else:
                st.caption("Change a Display Name and/or Real Name below, then Save. Display names must stay unique.")
                col_rh1, col_rh2 = st.columns([2, 2])
                col_rh1.markdown("**Display Name**")
                col_rh2.markdown("**Real Name**")

                for p in roster_rows:
                    pid = p["id"]
                    col_r1, col_r2 = st.columns([2, 2])
                    with col_r1:
                        st.text_input(
                            "Display name", value=p["username"], key=f"username_{pid}",
                            label_visibility="collapsed",
                        )
                    with col_r2:
                        st.text_input(
                            "Real name", value=p.get("full_name") or "", key=f"full_name_{pid}",
                            label_visibility="collapsed", placeholder="Not on file",
                        )

                if st.button("Save Changes", key="save_roster_changes", type="primary"):
                    # Validate every display name first (blank + duplicates,
                    # including collisions with players not being renamed) so
                    # a bad rename can't leave the save half-applied.
                    new_usernames = {}
                    errors = []
                    for p in roster_rows:
                        pid = p["id"]
                        new_username = st.session_state.get(f"username_{pid}", "").strip()
                        if not new_username:
                            errors.append(f"Display name for {p['username']} can't be blank.")
                        else:
                            new_usernames[pid] = new_username

                    seen_usernames = {}
                    for pid, uname in new_usernames.items():
                        if uname in seen_usernames and seen_usernames[uname] != pid:
                            errors.append(f"'{uname}' would be used by more than one player.")
                        seen_usernames[uname] = pid

                    if errors:
                        for err_msg in errors:
                            st.error(err_msg)
                    else:
                        renamed_summary = []
                        full_name_updates = 0
                        try:
                            for p in roster_rows:
                                pid = p["id"]
                                old_username = p["username"]
                                new_username = new_usernames[pid]
                                if new_username != old_username:
                                    rename_result = supabase.table("players").update({"username": new_username}).eq("id", pid).execute()
                                    if not rename_result.data:
                                        # The update ran with no error but matched/changed
                                        # nothing -- most likely a permissions (RLS) issue.
                                        # Say so plainly instead of claiming success.
                                        st.error(
                                            f"Supabase didn't confirm the rename went through for {old_username} -- "
                                            "no rows were updated. Try logging out and back in, then try again."
                                        )
                                        continue
                                    # Keep denormalized username columns in sync so past weeks
                                    # (leaderboard, exports) show the new name too, not just
                                    # picks made from here on -- same reason the merge feature
                                    # above rewrites username on every moved pick.
                                    supabase.table("picks").update({"username": new_username}).eq("user_id", pid).execute()
                                    try:
                                        supabase.table("pick_submissions").update({"username": new_username}).eq("user_id", pid).execute()
                                    except Exception:
                                        pass  # non-critical -- just an audit log for push notifications
                                    renamed_summary.append(f"{old_username} → {new_username}")

                                new_full_name = st.session_state.get(f"full_name_{pid}", "").strip()
                                if new_full_name != (p.get("full_name") or ""):
                                    supabase.table("players").update({"full_name": new_full_name or None}).eq("id", pid).execute()
                                    full_name_updates += 1

                            if renamed_summary or full_name_updates:
                                parts = []
                                if renamed_summary:
                                    parts.append(f"renamed {len(renamed_summary)} player(s) ({', '.join(renamed_summary)})")
                                if full_name_updates:
                                    parts.append(f"updated {full_name_updates} real name(s)")
                                st.session_state.roster_edit_done = "Saved -- " + " and ".join(parts) + "."
                                st.rerun()
                            else:
                                st.info("No changes to save.")
                        except Exception as e:
                            st.error(f"Database error: {e}")

    st.write("---")

    # 11. ADD A PLAYER WITHOUT AN ACCOUNT
    st.subheader("➕ Add a Player Without an Account")
    st.caption("For someone you're tracking who doesn't log in or have an email on file.")

    manual_player_name = st.text_input("Player name:", key="manual_player_name")
    if st.button("Add Player", key="add_manual_player_btn"):
        if not manual_player_name.strip():
            st.error("Enter a name.")
        else:
            try:
                _new_player_id = str(uuid.uuid4())
                supabase.table("players").insert({
                    "id": _new_player_id,
                    "username": manual_player_name.strip(),
                }).execute()
                supabase.table("league_members").insert({
                    "league_id": CURRENT_LEAGUE_ID, "user_id": _new_player_id, "role": "player",
                }).execute()
                st.success(f"Added {manual_player_name.strip()}.")
                st.rerun()
            except Exception as e:
                st.error(f"Database error: {e}")

    st.write("---")

    # 11a. BULK ADD PLAYERS WITHOUT ACCOUNTS
    st.subheader("📋 Bulk Add Players")
    st.caption("Paste one name per line to add several at once -- e.g. importing a whole roster from a spreadsheet.")

    bulk_names_text = st.text_area(
        "One player name per line:",
        height=150,
        key="bulk_player_names",
        placeholder="Trent Y.\nDusty Y.\nJoe P.\nJake H.",
    )

    if st.button("Add All", key="bulk_add_players_btn"):
        raw_names = [n.strip() for n in bulk_names_text.split("\n") if n.strip()]
        if not raw_names:
            st.error("Paste at least one name.")
        else:
            # Scoped to THIS league's roster, not every player system-wide --
            # the same display name is fine in two different leagues.
            existing_usernames = {p["username"] for p in get_league_players(CURRENT_LEAGUE_ID)}

            added, skipped = [], []
            for name in raw_names:
                if name in existing_usernames:
                    skipped.append(name)
                    continue
                try:
                    _bulk_player_id = str(uuid.uuid4())
                    supabase.table("players").insert({
                        "id": _bulk_player_id,
                        "username": name,
                    }).execute()
                    supabase.table("league_members").insert({
                        "league_id": CURRENT_LEAGUE_ID, "user_id": _bulk_player_id, "role": "player",
                    }).execute()
                    added.append(name)
                    existing_usernames.add(name)  # guard against duplicate lines in the same paste
                except Exception as e:
                    st.error(f"Failed to add {name}: {e}")

            if added:
                st.success(f"Added {len(added)} player(s): {', '.join(added)}")
            if skipped:
                st.info(f"Skipped {len(skipped)} already-existing name(s): {', '.join(skipped)}")
            st.rerun()

    st.write("---")

    # 13. MERGE A MANUAL PLAYER INTO A REAL ACCOUNT
    st.subheader("🔀 Merge a Manual Player into a Real Account")
    st.caption("Once someone you added manually creates a real login, combine their pick history under the real account.")

    merge_players_roster = get_league_players(CURRENT_LEAGUE_ID, order_by="username")
    if len(merge_players_roster) < 2:
        st.info("Need at least two player entries to merge.")
    else:
        merge_options = {p["username"]: p["id"] for p in merge_players_roster}
        col_from, col_to = st.columns(2)
        with col_from:
            merge_from_name = st.selectbox(
                "Merge FROM (the manual entry):", ["— Select a player —"] + sorted(merge_options.keys()), key="merge_from"
            )
        with col_to:
            to_choices = ["— Select a player —"] + [n for n in sorted(merge_options.keys()) if n != merge_from_name]
            merge_to_name = st.selectbox("Merge INTO (the real account):", to_choices, key="merge_to")

        if merge_from_name == "— Select a player —" or merge_to_name == "— Select a player —":
            st.info("Select both a FROM and an INTO player above to merge.")
        elif st.button("Merge Players", type="primary", key="merge_players_btn"):
            from_id = merge_options[merge_from_name]
            to_id = merge_options[merge_to_name]

            from_picks = supabase.table("picks").select("*").eq("user_id", from_id).execute().data
            to_picks = supabase.table("picks").select("week_number, game_id").eq("user_id", to_id).execute().data

            to_game_ids_by_week = {}
            for p in to_picks:
                to_game_ids_by_week.setdefault(p["week_number"], set()).add(p["game_id"])

            conflict_weeks = sorted({
                p["week_number"] for p in from_picks
                if p["game_id"] in to_game_ids_by_week.get(p["week_number"], set())
            })

            # If the manual entry (FROM) was marked paid but the real account
            # (TO) wasn't, carry that payment status/method over too --
            # otherwise it's lost for good once the FROM entry is deleted.
            # If TO is already marked paid, leave it alone rather than
            # overwrite a status that may have been set more recently.
            from_player = next((p for p in merge_players_roster if p["id"] == from_id), {})
            to_player = next((p for p in merge_players_roster if p["id"] == to_id), {})
            carry_payment = bool(from_player.get("paid")) and not bool(to_player.get("paid"))

            st.session_state.pending_merge = {
                "from_id": from_id, "from_name": merge_from_name,
                "to_id": to_id, "to_name": merge_to_name,
                "from_picks_count": len(from_picks),
                "conflict_weeks": conflict_weeks,
                "carry_payment": carry_payment,
                "from_payment_method": from_player.get("payment_method"),
                "from_payment_method_other": from_player.get("payment_method_other"),
                "completed": False,
            }
            st.rerun()

    if st.session_state.get("pending_merge"):
        confirm_merge(st.session_state.pending_merge)

    st.write("---")

    # 14. PLAYER PAYMENT STATUS
    st.subheader("💰 Player Payment Status")

    _pool_summary = compute_pool_summary(get_current_season(), get_league_players(CURRENT_LEAGUE_ID))
    if _pool_summary:
        _now_pool_bits = format_payout_bits(_pool_summary["payouts_now"])
        _full_pool_bits = format_payout_bits(_pool_summary["payouts_full"])
        _free_play_note = (
            f" ({_pool_summary['free_play_count']} on a free play, not counted)"
            if _pool_summary["free_play_count"] else ""
        )
        st.info(
            f"💰 **${_pool_summary['collected']:,.2f}** in the pool right now "
            f"({_pool_summary['paid_count']} of {_pool_summary['total_count']} paid){_free_play_note} — {_now_pool_bits}.\n\n"
            f"If everyone pays: **${_pool_summary['target']:,.2f}** total — {_full_pool_bits}.\n\n"
            "Change the buy-in or payout structure under the Leagues tab's Edit League panel."
        )

    players_for_payment = get_league_players(CURRENT_LEAGUE_ID, order_by="username")
    if not players_for_payment:
        st.info("No players yet -- they need to log in at least once before they show up here.")
    else:
        edit_payment_status = st.checkbox("✏️ Edit payment status", key="edit_payment_status")

        if not edit_payment_status:
            def _payment_method_label(p):
                if p.get("free_play"):
                    return "Free"
                if not p.get("paid"):
                    return "—"
                method = p.get("payment_method") or "—"
                if method == "Other" and p.get("payment_method_other"):
                    return f"Other ({p['payment_method_other']})"
                return method

            def _paid_label(p):
                if p.get("free_play"):
                    return "🎟️ Free Play"
                return "✅" if p.get("paid") else "❌"

            st.dataframe(
                [
                    {
                        "Player": p["username"],
                        "Real Name": p.get("full_name") or "—",
                        "Paid?": _paid_label(p),
                        "Payment Method": _payment_method_label(p),
                    }
                    for p in players_for_payment
                ],
                use_container_width=True, hide_index=True,
            )
        else:
            # Built as individual per-row widgets (not st.data_editor) specifically
            # because a data_editor column can't be conditionally disabled based on
            # another column's value in the same row -- there's no way to grey out
            # "Payment Method" only when that row's "Paid" checkbox is off. Separate
            # widgets can see each other's live state on every rerun, which is what
            # makes that actually possible.
            method_options = ["", "CashApp", "Venmo", "Cash", "Other"]

            col_h1, col_h2, col_h3, col_h4, col_h5 = st.columns([2, 1, 2, 2, 1])
            col_h1.markdown("**Player**")
            col_h2.markdown("**Paid?**")
            col_h3.markdown("**Payment Method**")
            col_h4.markdown("**Other Method (if 'Other')**")
            col_h5.markdown("**Free Play?**")
            st.caption("Free Play -- a comped entry (e.g. yours) that plays for standings but never counts toward the pool.")

            for p in players_for_payment:
                pid = p["id"]
                col1, col2, col3, col4, col5 = st.columns([2, 1, 2, 2, 1])

                with col1:
                    st.write(p["username"])
                    if p.get("full_name"):
                        st.caption(p["full_name"])
                with col2:
                    paid_checked = st.checkbox("Paid?", value=bool(p.get("paid")), key=f"paid_{pid}", label_visibility="collapsed")
                with col3:
                    current_method = p.get("payment_method") or ""
                    method_index = method_options.index(current_method) if current_method in method_options else 0
                    selected_method = st.selectbox(
                        "Method", method_options, index=method_index, key=f"method_{pid}",
                        disabled=not paid_checked, label_visibility="collapsed",
                    )
                with col4:
                    st.text_input(
                        "Other", value=p.get("payment_method_other") or "", key=f"other_{pid}",
                        disabled=(not paid_checked) or selected_method != "Other", label_visibility="collapsed",
                        placeholder="Describe other method",
                    )
                with col5:
                    st.checkbox(
                        "Free Play?", value=bool(p.get("free_play")), key=f"free_play_{pid}",
                        label_visibility="collapsed",
                    )

            if st.button("Save Payment Status", key="save_payment_status"):
                try:
                    for p in players_for_payment:
                        pid = p["id"]
                        paid_checked = st.session_state.get(f"paid_{pid}", False)
                        # Defensive: even if a disabled widget somehow retained a
                        # stale value, never save a method/other for someone unpaid.
                        selected_method = st.session_state.get(f"method_{pid}", "") if paid_checked else ""
                        other_val = st.session_state.get(f"other_{pid}", "") if (paid_checked and selected_method == "Other") else ""
                        free_play_checked = st.session_state.get(f"free_play_{pid}", False)
                        # paid/payment_method/payment_method_other/free_play
                        # live on league_members, scoped to this league --
                        # not on the global players row (see
                        # shared.get_league_players).
                        supabase.table("league_members").update({
                            "paid": bool(paid_checked),
                            "payment_method": selected_method or None,
                            "payment_method_other": other_val or None,
                            "free_play": bool(free_play_checked),
                        }).eq("league_id", CURRENT_LEAGUE_ID).eq("user_id", pid).execute()
                    st.success("Payment status updated.")
                except Exception as e:
                    st.error(f"Database error: {e}")

    st.write("---")

    # 15. DELETE A PLAYER
    st.subheader("🗑️ Delete a Player")
    st.caption("For a player added by mistake, a duplicate, or someone who's leaving the league entirely.")

    players_for_delete = get_league_players(CURRENT_LEAGUE_ID, order_by="username")
    if not players_for_delete:
        st.info("No players found yet.")
    else:
        delete_player_options = {p["username"]: p["id"] for p in players_for_delete}
        selected_delete_player = st.selectbox(
            "Player to delete:", ["— Select a player —"] + sorted(delete_player_options.keys()), key="delete_player_select"
        )

        if selected_delete_player == "— Select a player —":
            st.info("Select a player above to delete them.")
        else:
            selected_delete_id = delete_player_options[selected_delete_player]

            if st.button(f"Delete {selected_delete_player}", key="delete_player_btn"):
                picks_for_player = supabase.table("picks").select("week_number").eq("user_id", selected_delete_id).execute().data
                _delete_memberships = supabase.table("league_members").select("league_id").eq("user_id", selected_delete_id).execute().data or []
                _in_other_leagues = any(m["league_id"] != CURRENT_LEAGUE_ID for m in _delete_memberships)
                st.session_state.pending_player_delete = {
                    "player_id": selected_delete_id,
                    "name": selected_delete_player,
                    "picks_count": len(picks_for_player),
                    "weeks_count": len({p["week_number"] for p in picks_for_player}),
                    "in_other_leagues": _in_other_leagues,
                }
                st.rerun()

    if st.session_state.get("pending_player_delete"):
        confirm_delete_player(st.session_state.pending_player_delete)

    st.write("---")


with tab_exports:
    # 9. EXPORT SLATE TO EXCEL
    st.subheader("📊 Export Slate to Excel")
    export_week = section_week_selector("export_week", active_week, "Week to export:")

    export_games = supabase.table("games").select("*").eq("week_number", export_week).eq("season_id", get_current_season_id()).execute().data

    if not export_games:
        st.info(f"No games found for Week {export_week}.")
    else:
        def build_slate_workbook(games_rows, week_number):
            wb = Workbook()
            ws = wb.active
            ws.title = f"Week {week_number}"[:31]

            headers = ["#", "FAVORITE", "#", "UNDERDOG", "SPREAD", "KICKOFF (ET)", "TV"]
            thin_side = Side(style="thin", color="000000")
            thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
            # Red (not black) so it can't be mistaken for the ordinary grid lines.
            # Applied to BOTH the bottom of the last row of one league AND the top
            # of the first row of the next -- Excel can render competing border
            # styles between two adjacent cells inconsistently (whichever side
            # "wins" isn't guaranteed), so reinforcing from both sides removes
            # that ambiguity entirely.
            red_thick_side = Side(style="thick", color="FFFF0000")
            thick_bottom_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=red_thick_side)
            thick_top_border = Border(left=thin_side, right=thin_side, top=red_thick_side, bottom=thin_side)
            NUMBER_COLS = (1, 3)  # the two "#" columns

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
                cell.border = thin_border

            sorted_games = sorted(games_rows, key=lambda g: (g.get("kickoff_time") or "", g.get("game_id") or ""))

            for i, g in enumerate(sorted_games, start=1):
                fav_num = 2 * i - 1  # favorites get odd numbers
                und_num = 2 * i      # underdogs get even numbers

                fav_team = g.get("favorite_team", "")
                und_team = g.get("underdog_team", "")
                fav_team = f"{fav_team} (Home)" if g.get("favorite_team_home") else fav_team
                und_team = f"{und_team} (Home)" if g.get("underdog_team_home") else und_team
                spread_number = (g.get("spread_value") or "").rsplit(" ", 1)[-1]

                kickoff_display = g.get("kickoff_time", "") or ""
                try:
                    kickoff_dt = datetime.fromisoformat(kickoff_display.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
                    kickoff_display = kickoff_dt.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
                except (ValueError, AttributeError):
                    pass

                tv_network = g.get("tv_network", "") or ""

                row_idx = i + 2
                ws.append([fav_num, fav_team, und_num, und_team, spread_number, kickoff_display, tv_network])
                stripe_fill = PatternFill(start_color="FFF2F2F2", end_color="FFF2F2F2", fill_type="solid") if i % 2 == 0 else None
                for col_idx in range(1, len(headers) + 1):
                    cell = ws.cell(row=row_idx, column=col_idx)
                    cell.font = Font(name="Arial", bold=(col_idx in NUMBER_COLS))
                    cell.border = thin_border
                    if stripe_fill:
                        cell.fill = stripe_fill

                # Mark the league changing (e.g. last CFB game before NFL games
                # start) with a bold line across the row, so it's easy to spot
                # where one league's games end and the other's begin. Applied to
                # BOTH the last row of the old league (bottom) and the first row
                # of the new league (top) -- see the comment above where these
                # border objects are defined.
                next_game = sorted_games[i] if i < len(sorted_games) else None
                prev_game = sorted_games[i - 2] if i >= 2 else None

                if next_game and next_game.get("league") != g.get("league"):
                    for col_idx in range(1, len(headers) + 1):
                        ws.cell(row=row_idx, column=col_idx).border = thick_bottom_border
                elif prev_game and prev_game.get("league") != g.get("league"):
                    for col_idx in range(1, len(headers) + 1):
                        ws.cell(row=row_idx, column=col_idx).border = thick_top_border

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

        excel_buffer = build_slate_workbook(export_games, export_week)
        st.download_button(
            "⬇️ Download Week's Slate (.xlsx)",
            data=excel_buffer,
            file_name=f"week_{export_week}_slate.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    st.write("---")

    # 9a. EXPORT EVERYONE'S PICKS (BEFORE GRADING)
    st.subheader("📤 Export Everyone's Picks")
    st.caption("The list you'd send out Saturday morning, before any games are graded -- just names and pick numbers.")

    picks_export_week = section_week_selector("picks_export_week", active_week)

    _season_id_export = get_current_season_id()
    picks_export_games = supabase.table("games").select("*").eq("week_number", picks_export_week).eq("season_id", _season_id_export).execute().data
    picks_export_picks = supabase.table("picks").select("*").eq("week_number", picks_export_week).eq("season_id", _season_id_export).execute().data
    picks_export_players = get_league_players(CURRENT_LEAGUE_ID, order_by="username")

    if not picks_export_games:
        st.info(f"No games loaded for Week {picks_export_week} yet.")
    elif not picks_export_picks:
        st.info(f"No picks submitted yet for Week {picks_export_week}.")
    else:
        def build_picks_only_workbook(week_number, players_rows, picks_rows, games_rows):
            numbers_map = compute_game_numbers(games_rows)
            games_map = {g["game_id"]: g for g in games_rows}

            picks_by_user = {}
            for pk in picks_rows:
                g = games_map.get(pk["game_id"])
                if not g:
                    continue
                nums = numbers_map.get(pk["game_id"], {})
                is_fav = pk["selected_team"] == g.get("favorite_team")
                num = nums.get("fav_num") if is_fav else nums.get("und_num")
                if num is None:
                    continue
                picks_by_user.setdefault(pk["user_id"], []).append(num)

            wb = Workbook()
            ws = wb.active
            ws.title = f"Week {week_number} Picks"[:31]

            headers = ["Player", f"Week {week_number} Picks"]
            ws.append(headers)
            for col_idx in range(1, len(headers) + 1):
                cell = ws.cell(row=1, column=col_idx)
                cell.font = Font(name="Arial", bold=True, color="FFFFFF")
                cell.fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                cell.alignment = Alignment(horizontal="center")

            rows_with_picks = [p for p in players_rows if p["id"] in picks_by_user]
            rows_with_picks.sort(key=lambda p: p["username"])

            for p in rows_with_picks:
                nums = sorted(picks_by_user[p["id"]])
                ws.append([p["username"], ",".join(str(n) for n in nums)])
                r_idx = ws.max_row
                name_cell = ws.cell(row=r_idx, column=1)
                name_cell.font = Font(name="Arial", bold=True)
                paid_color = "FF00B050" if p.get("paid") else "FFFF0000"
                name_cell.fill = PatternFill(start_color=paid_color, end_color=paid_color, fill_type="solid")
                ws.cell(row=r_idx, column=2).font = Font(name="Arial")

            for col_idx, header in enumerate(headers, start=1):
                col_letter = get_column_letter(col_idx)
                longest = max(
                    [len(str(header))] +
                    [len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(2, ws.max_row + 1)]
                )
                ws.column_dimensions[col_letter].width = min(longest + 3, 40)

            ws.freeze_panes = "A2"

            buffer = io.BytesIO()
            wb.save(buffer)
            buffer.seek(0)
            return buffer

        picks_only_buffer = build_picks_only_workbook(int(picks_export_week), picks_export_players, picks_export_picks, picks_export_games)
        st.download_button(
            f"⬇️ Download Week {int(picks_export_week)} Picks (.xlsx)",
            data=picks_only_buffer,
            file_name=f"week_{int(picks_export_week)}_picks.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    st.write("---")

    # 9b. EXPORT FINAL SCORES (separate from the pre-game slate export above --
    # deliberately not touching that one, since it goes out on WhatsApp as-is)
    st.subheader("🏁 Export Final Scores & Spreads")
    st.caption("For after the week wraps up -- teams, spread, and final score, with whoever covered highlighted. No kickoff times or TV.")

    scores_export_week = section_week_selector("scores_export_week", active_week, "Week to export:")
    scores_export_games = supabase.table("games").select("*").eq("week_number", scores_export_week).eq("season_id", get_current_season_id()).execute().data

    if not scores_export_games:
        st.info(f"No games found for Week {scores_export_week}.")
    else:
        def build_final_scores_workbook(games_rows, week_number):
            wb = Workbook()
            ws = wb.active
            ws.title = f"Week {week_number} Scores"[:31]

            headers = ["#", "FAVORITE", "#", "UNDERDOG", "SPREAD"]

            ws.append([f"Week {week_number} Final Scores"])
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

            sorted_games = sorted(games_rows, key=lambda g: (g.get("kickoff_time") or "", g.get("game_id") or ""))
            for i, g in enumerate(sorted_games, start=1):
                fav_num = 2 * i - 1
                und_num = 2 * i

                fav_team = g.get("favorite_team", "")
                und_team = g.get("underdog_team", "")
                fav_team_display = f"{fav_team} (Home)" if g.get("favorite_team_home") else fav_team
                und_team_display = f"{und_team} (Home)" if g.get("underdog_team_home") else und_team
                spread_number = (g.get("spread_value") or "").rsplit(" ", 1)[-1]

                is_final = g.get("status") == "final"
                winning_team = g.get("winning_team")
                if is_final and g.get("home_score") is not None and g.get("away_score") is not None:
                    fav_score = g["home_score"] if g.get("favorite_team_home") else g["away_score"]
                    und_score = g["home_score"] if g.get("underdog_team_home") else g["away_score"]
                    fav_team_display += f" - {fav_score}"
                    und_team_display += f" - {und_score}"

                row_idx = i + 2
                ws.append([fav_num, fav_team_display, und_num, und_team_display, spread_number])
                for col_idx in range(1, len(headers) + 1):
                    ws.cell(row=row_idx, column=col_idx).font = Font(name="Arial")

                if is_final and winning_team:
                    highlight_col = 2 if winning_team == fav_team else 4 if winning_team == und_team else None
                    if highlight_col:
                        cell = ws.cell(row=row_idx, column=highlight_col)
                        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
                        cell.fill = PatternFill(start_color="FF2E7D32", end_color="FF2E7D32", fill_type="solid")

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

        scores_buffer = build_final_scores_workbook(scores_export_games, scores_export_week)
        st.download_button(
            "⬇️ Download Final Scores (.xlsx)",
            data=scores_buffer,
            file_name=f"week_{scores_export_week}_final_scores.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    st.write("---")

    # 16. EXPORT SEASON TRACKER
    st.subheader("📥 Export Season Tracker (.xlsx)")
    st.caption("A running week-by-week win/loss breakdown for every player, in the same style as your old sheet.")

    # game_week_status pre-aggregates one row per week (with any_final
    # already computed server-side) instead of one row per game -- same
    # reason picks_week_tallies exists: an unfiltered pull of the whole
    # games table would silently truncate at Supabase's 1000-row API cap
    # once it grows past that, the same way the Leaderboard page's picks
    # query already did.
    all_week_status_rows = supabase.table("game_week_status").select("week_number, any_final").eq("season_id", get_current_season_id()).execute().data
    graded_weeks = sorted({g["week_number"] for g in all_week_status_rows if g.get("any_final")})

    if not graded_weeks:
        st.info("No graded weeks yet -- use 'Grade Finished Games' above first.")
    else:
        players_for_export = get_league_players(CURRENT_LEAGUE_ID, order_by="username")
        if not players_for_export:
            st.info("No players found yet.")
        else:
            def build_season_tracker_workbook(players_rows, weeks):
                wb = Workbook()
                ws = wb.active
                ws.title = "Season Tracker"

                headers = ["Player"]
                for wk in weeks:
                    headers += [f"Week {wk} Picks", f"Week {wk} Wins", f"Week {wk} Loss", f"Week {wk} W", f"Week {wk} L"]
                headers += ["Overall Wins", "Overall Losses", "Place"]

                ws.append(headers)
                for col_idx in range(1, len(headers) + 1):
                    cell = ws.cell(row=1, column=col_idx)
                    cell.font = Font(name="Arial", bold=True, color="FFFFFF")
                    cell.fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                    cell.alignment = Alignment(horizontal="center")

                # Pre-fetch each week's games/picks once
                week_game_numbers, week_games_by_id, week_picks = {}, {}, {}
                for wk in weeks:
                    games_this_week = supabase.table("games").select("*").eq("week_number", wk).eq("season_id", get_current_season_id()).execute().data
                    week_game_numbers[wk] = compute_game_numbers(games_this_week)
                    week_games_by_id[wk] = {g["game_id"]: g for g in games_this_week}
                    week_picks[wk] = supabase.table("picks").select("*").eq("week_number", wk).eq("season_id", get_current_season_id()).execute().data

                # Build every player's row data first so ranking can happen before writing
                player_rows_data = []
                for p in players_rows:
                    weekly_cells = []
                    weekly_raw = []  # one entry per week: (picks_nums, win_nums, loss_nums), for coloring after append
                    total_wins, total_losses = 0, 0

                    for wk in weeks:
                        games_map = week_games_by_id[wk]
                        numbers_map = week_game_numbers[wk]
                        player_picks = [pk for pk in week_picks[wk] if pk["user_id"] == p["id"]]

                        picks_nums, win_nums, loss_nums = [], [], []
                        for pk in player_picks:
                            g = games_map.get(pk["game_id"])
                            if not g:
                                continue
                            nums = numbers_map.get(pk["game_id"], {})
                            is_fav = pk["selected_team"] == g.get("favorite_team")
                            num = nums.get("fav_num") if is_fav else nums.get("und_num")
                            if num is None:
                                continue
                            picks_nums.append(num)
                            if pk.get("result") == "win":
                                win_nums.append(num)
                            elif pk.get("result") == "loss":
                                loss_nums.append(num)

                        picks_nums.sort(); win_nums.sort(); loss_nums.sort()
                        weekly_raw.append((picks_nums, win_nums, loss_nums))
                        weekly_cells += [
                            None,  # Picks -- filled in with colored rich text after the row is appended
                            ",".join(str(n) for n in win_nums),
                            ",".join(str(n) for n in loss_nums),
                            len(win_nums),
                            len(loss_nums),
                        ]
                        total_wins += len(win_nums)
                        total_losses += len(loss_nums)

                    player_rows_data.append({
                        "username": p["username"],
                        "paid": bool(p.get("paid")),
                        "weekly_cells": weekly_cells,
                        "weekly_raw": weekly_raw,
                        "total_wins": total_wins,
                        "total_losses": total_losses,
                    })

                # Competition ranking -- ties share a place, same as your RANK() formula
                for row in player_rows_data:
                    row["place"] = sum(1 for r in player_rows_data if r["total_wins"] > row["total_wins"]) + 1
                player_rows_data.sort(key=lambda r: (-r["total_wins"], r["username"]))

                for row in player_rows_data:
                    ws.append([row["username"]] + row["weekly_cells"] + [row["total_wins"], row["total_losses"], row["place"]])
                    r_idx = ws.max_row
                    name_cell = ws.cell(row=r_idx, column=1)
                    name_cell.font = Font(name="Arial", bold=True)
                    paid_color = "FF00B050" if row["paid"] else "FFFF0000"
                    name_cell.fill = PatternFill(start_color=paid_color, end_color=paid_color, fill_type="solid")

                    for week_idx, (picks_nums, win_nums, loss_nums) in enumerate(row["weekly_raw"]):
                        picks_col = 2 + week_idx * 5  # 1-based: Player is col 1, then 5 cols per week
                        ws.cell(row=r_idx, column=picks_col).value = colored_picks_richtext(picks_nums, win_nums, loss_nums)
                        for offset in (1, 2, 3, 4):  # Wins, Loss, W, L -- everything except the Picks column
                            ws.cell(row=r_idx, column=picks_col + offset).font = Font(name="Arial")

                    # Overall Wins / Overall Losses / Place columns, at the very end
                    for col_idx in range(2 + len(row["weekly_raw"]) * 5, len(headers) + 1):
                        ws.cell(row=r_idx, column=col_idx).font = Font(name="Arial")

                for col_idx in range(1, len(headers) + 1):
                    col_letter = get_column_letter(col_idx)
                    longest = max(
                        [len(str(headers[col_idx - 1]))] +
                        [len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(2, ws.max_row + 1)]
                    )
                    ws.column_dimensions[col_letter].width = min(longest + 3, 22)

                ws.freeze_panes = "B2"

                buffer = io.BytesIO()
                wb.save(buffer)
                buffer.seek(0)
                return buffer

            tracker_buffer = build_season_tracker_workbook(players_for_export, graded_weeks)
            st.download_button(
                "⬇️ Download Season Tracker (.xlsx)",
                data=tracker_buffer,
                file_name="season_tracker.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

    st.write("---")

    # 17. EXPORT WEEK + SEASON RESULTS (what you'd send out to the group)
    st.subheader("📤 Export Week + Season Results")
    st.caption("What you'd send out after grading a week: that week's individual results, plus updated season standings.")

    results_week = section_week_selector("results_export_week", active_week, "Week to report on:")

    if results_week not in graded_weeks:
        st.info(f"Week {int(results_week)} hasn't been graded yet -- use 'Grade Finished Games' above first.")
    else:
        players_for_results = get_league_players(CURRENT_LEAGUE_ID, order_by="username")
        if not players_for_results:
            st.info("No players found yet.")
        else:
            def build_week_and_season_workbook(players_rows, target_week, all_graded_weeks):
                wb = Workbook()

                def style_header(ws, headers):
                    ws.append(headers)
                    for col_idx in range(1, len(headers) + 1):
                        cell = ws.cell(row=1, column=col_idx)
                        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
                        cell.fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                        cell.alignment = Alignment(horizontal="center")

                def autosize(ws, headers):
                    for col_idx, header in enumerate(headers, start=1):
                        col_letter = get_column_letter(col_idx)
                        longest = max(
                            [len(str(header))] +
                            [len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(2, ws.max_row + 1)]
                        )
                        ws.column_dimensions[col_letter].width = min(longest + 3, 22)
                    ws.freeze_panes = "A2"

                # --- Sheet 1: this week's individual results ---
                ws1 = wb.active
                ws1.title = f"Week {target_week} Results"[:31]

                week_games = supabase.table("games").select("*").eq("week_number", target_week).eq("season_id", get_current_season_id()).execute().data
                numbers_map = compute_game_numbers(week_games)
                games_map = {g["game_id"]: g for g in week_games}
                week_picks_rows = supabase.table("picks").select("*").eq("week_number", target_week).eq("season_id", get_current_season_id()).execute().data

                headers1 = ["Player", "Picks", "Wins", "Loss", "W", "L"]
                style_header(ws1, headers1)

                week_rows_data = []
                for p in players_rows:
                    player_picks = [pk for pk in week_picks_rows if pk["user_id"] == p["id"]]
                    if not player_picks:
                        continue
                    picks_nums, win_nums, loss_nums = [], [], []
                    for pk in player_picks:
                        g = games_map.get(pk["game_id"])
                        if not g:
                            continue
                        nums = numbers_map.get(pk["game_id"], {})
                        is_fav = pk["selected_team"] == g.get("favorite_team")
                        num = nums.get("fav_num") if is_fav else nums.get("und_num")
                        if num is None:
                            continue
                        picks_nums.append(num)
                        if pk.get("result") == "win":
                            win_nums.append(num)
                        elif pk.get("result") == "loss":
                            loss_nums.append(num)
                    picks_nums.sort(); win_nums.sort(); loss_nums.sort()
                    week_rows_data.append({
                        "username": p["username"], "picks": picks_nums, "wins": win_nums,
                        "losses": loss_nums, "w": len(win_nums), "l": len(loss_nums),
                        "paid": bool(p.get("paid")),
                    })

                week_rows_data.sort(key=lambda r: (-r["w"], r["l"], r["username"]))
                for r in week_rows_data:
                    ws1.append([
                        r["username"], None, ",".join(map(str, r["wins"])),
                        ",".join(map(str, r["losses"])), r["w"], r["l"],
                    ])
                    row_idx = ws1.max_row
                    ws1.cell(row=row_idx, column=2).value = colored_picks_richtext(r["picks"], r["wins"], r["losses"])
                    name_cell = ws1.cell(row=row_idx, column=1)
                    name_cell.font = Font(name="Arial", bold=True)
                    paid_color = "FF00B050" if r["paid"] else "FFFF0000"
                    name_cell.fill = PatternFill(start_color=paid_color, end_color=paid_color, fill_type="solid")
                    for col_idx in (3, 4, 5, 6):
                        ws1.cell(row=row_idx, column=col_idx).font = Font(name="Arial")

                autosize(ws1, headers1)

                # --- Sheet 2: season standings ---
                ws2 = wb.create_sheet(title="Season Standings")

                header_font = Font(name="Arial", bold=True, color="FFFFFF")
                header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                center = Alignment(horizontal="center")
                divider = Border(right=Side(style="thin", color="000000"))

                ws2.cell(row=1, column=1, value="Player")
                ws2.merge_cells(start_row=1, start_column=1, end_row=2, end_column=1)
                ws2.cell(row=1, column=2, value="Overall Record")
                ws2.merge_cells(start_row=1, start_column=2, end_row=1, end_column=3)
                ws2.cell(row=1, column=4, value="Place")
                ws2.merge_cells(start_row=1, start_column=4, end_row=2, end_column=4)
                ws2.cell(row=1, column=5, value="Paid")
                ws2.merge_cells(start_row=1, start_column=5, end_row=2, end_column=5)

                for hdr_row in (1, 2):
                    for col_idx in range(1, 6):
                        cell = ws2.cell(row=hdr_row, column=col_idx)
                        cell.font = header_font
                        cell.fill = header_fill
                        cell.alignment = center

                season_totals = {}
                for wk in all_graded_weeks:
                    picks_wk = supabase.table("picks").select("user_id, result").eq("week_number", wk).eq("season_id", get_current_season_id()).execute().data
                    for pk in picks_wk:
                        uid = pk["user_id"]
                        totals = season_totals.setdefault(uid, {"wins": 0, "losses": 0})
                        if pk.get("result") == "win":
                            totals["wins"] += 1
                        elif pk.get("result") == "loss":
                            totals["losses"] += 1

                season_rows = []
                for p in players_rows:
                    totals = season_totals.get(p["id"], {"wins": 0, "losses": 0})
                    wins, losses = totals["wins"], totals["losses"]
                    season_rows.append({
                        "username": p["username"], "wins": wins, "losses": losses,
                        "paid": bool(p.get("paid")),
                    })

                for row in season_rows:
                    row["place"] = sum(1 for r in season_rows if r["wins"] > row["wins"]) + 1
                season_rows.sort(key=lambda r: (-r["wins"], r["losses"], r["username"]))

                medal_colors = {1: "FFD700", 2: "C0C0C0", 3: "CD7F32"}

                for row in season_rows:
                    ws2.append([row["username"], row["wins"], row["losses"], row["place"], "Yes" if row["paid"] else "No"])
                    r_idx = ws2.max_row
                    name_cell = ws2.cell(row=r_idx, column=1)
                    name_cell.font = Font(name="Arial", bold=True)
                    paid_color = "FF00B050" if row["paid"] else "FFFF0000"
                    name_cell.fill = PatternFill(start_color=paid_color, end_color=paid_color, fill_type="solid")
                    for col_idx in (2, 3, 4, 5):
                        ws2.cell(row=r_idx, column=col_idx).font = Font(name="Arial")
                    ws2.cell(row=r_idx, column=2).border = divider  # vertical line between wins/losses

                    if row["place"] in medal_colors:
                        place_cell = ws2.cell(row=r_idx, column=4)
                        place_cell.font = Font(name="Arial", bold=True)
                        place_color = medal_colors[row["place"]]
                        place_cell.fill = PatternFill(start_color=place_color, end_color=place_color, fill_type="solid")

                headers2_display = ["Player", "Overall Record", "", "Place", "Paid"]
                for col_idx, header in enumerate(headers2_display, start=1):
                    col_letter = get_column_letter(col_idx)
                    longest = max(
                        [len(str(header))] +
                        [len(str(ws2.cell(row=r, column=col_idx).value or "")) for r in range(3, ws2.max_row + 1)]
                    )
                    ws2.column_dimensions[col_letter].width = min(longest + 3, 22)
                ws2.freeze_panes = "A3"

                buffer = io.BytesIO()
                wb.save(buffer)
                buffer.seek(0)
                return buffer

            results_buffer = build_week_and_season_workbook(players_for_results, int(results_week), graded_weeks)
            st.download_button(
                f"⬇️ Download Week {int(results_week)} + Season Results (.xlsx)",
                data=results_buffer,
                file_name=f"week_{int(results_week)}_and_season_results.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

with tab_requests:

    def _players_username_map():
        """id -> username for every player on this league's roster, used to
        show who requested/created something without a join query per row."""
        rows = get_league_players(CURRENT_LEAGUE_ID)
        return {r["id"]: r.get("username", "Unknown") for r in rows}


    def _batch_poll_data(polls):
        """For a list of poll rows, fetches every poll_option and tallies
        every poll_vote in just two queries total (one .in_("poll_id", ...)
        each), instead of the two-per-poll queries this used to run in both
        loops below -- ~2 queries for every single poll shown on this tab,
        however many there were. Returns (options_by_poll_id,
        tally_by_poll_id), each keyed by poll id; a poll with no options or
        no votes simply isn't a key, so callers use .get(poll["id"], ...)."""
        poll_ids = [p["id"] for p in polls]
        if not poll_ids:
            return {}, {}
        all_options = (
            supabase.table("poll_options").select("*").in_("poll_id", poll_ids)
            .order("sort_order").execute().data or []
        )
        options_by_poll = {}
        for opt in all_options:
            options_by_poll.setdefault(opt["poll_id"], []).append(opt)

        all_votes = supabase.table("poll_votes").select("option_id, poll_id").in_("poll_id", poll_ids).execute().data or []
        tally_by_poll = {}
        for v in all_votes:
            poll_tally = tally_by_poll.setdefault(v["poll_id"], {})
            oid = v["option_id"]
            poll_tally[oid] = poll_tally.get(oid, 0) + 1
        return options_by_poll, tally_by_poll


    def _duration_to_closes_at(duration_label):
        """Returns (auto_close, closes_at) for a preset duration selectbox
        label. Custom date/time is handled separately in _poll_options_form."""
        now = datetime.now(timezone.utc)
        mapping = {
            "1 hour": timedelta(hours=1),
            "6 hours": timedelta(hours=6),
            "1 day": timedelta(days=1),
            "2 days": timedelta(days=2),
            "3 days": timedelta(days=3),
            "1 week": timedelta(weeks=1),
        }
        if duration_label == "No time limit (close manually)":
            return False, None
        return True, (now + mapping[duration_label]).isoformat()


    def _poll_options_form(key_prefix, default_title="", default_description=""):
        """Shared title/description/options/duration inputs for both the
        accept-a-request flow and the create-a-vote-directly flow. Returns
        (title, description, options_list, auto_close, closes_at) or None if
        the form hasn't been submitted (or was submitted invalid)."""
        title = st.text_input("Vote title", value=default_title, key=f"{key_prefix}_title")
        description = st.text_area("Description (optional)", value=default_description, key=f"{key_prefix}_desc", height=80)
        options_text = st.text_area(
            "Answer options (one per line)", key=f"{key_prefix}_options", height=100,
            placeholder="Winner takes all\n90% winner / 10% 2nd place\n80% winner / 15% 2nd / 5% 3rd",
        )
        duration_label = st.selectbox(
            "How long should voting stay open?",
            ["1 hour", "6 hours", "1 day", "2 days", "3 days", "1 week", "Custom date & time", "No time limit (close manually)"],
            index=2, key=f"{key_prefix}_duration",
        )

        custom_date, custom_time = None, None
        if duration_label == "Custom date & time":
            default_dt = datetime.now(ZoneInfo("America/New_York")) + timedelta(days=1)
            col_date, col_time = st.columns(2)
            with col_date:
                custom_date = st.date_input("Close date", value=default_dt.date(), key=f"{key_prefix}_custom_date")
            with col_time:
                custom_time = st.time_input("Close time", value=default_dt.time().replace(second=0, microsecond=0), key=f"{key_prefix}_custom_time")
            st.caption("Eastern time")

        if st.button("🗳️ Push out for a vote", key=f"{key_prefix}_submit", type="primary"):
            options = [line.strip() for line in options_text.splitlines() if line.strip()]
            if not title.strip():
                st.warning("Give the vote a title first.")
                return None
            if len(options) < 2:
                st.warning("Add at least 2 answer options (one per line).")
                return None
            if duration_label == "Custom date & time":
                closes_local = datetime.combine(custom_date, custom_time).replace(tzinfo=ZoneInfo("America/New_York"))
                closes_utc = closes_local.astimezone(timezone.utc)
                if closes_utc <= datetime.now(timezone.utc):
                    st.warning("Pick a close date/time in the future.")
                    return None
                auto_close, closes_at = True, closes_utc.isoformat()
            else:
                auto_close, closes_at = _duration_to_closes_at(duration_label)
            return title.strip(), description.strip(), options, auto_close, closes_at
        return None


    st.subheader("💡 Pending Feature Requests")
    pending_requests = (
        supabase.table("feature_requests").select("*").eq("status", "pending")
        .order("created_at", desc=True).execute().data or []
    )
    players_map = _players_username_map()

    if not pending_requests:
        st.caption("No pending requests -- you're all caught up.")
    else:
        for req in pending_requests:
            requester_name = players_map.get(req["requester_id"], "Unknown")
            with st.container(border=True):
                st.markdown(f"**{req['title']}** — submitted by {requester_name}")
                if req.get("description"):
                    st.write(req["description"])
                st.caption(f"Submitted {req['created_at'][:16].replace('T', ' ')} UTC")

                col_deny, col_accept = st.columns([1, 2])
                with col_deny:
                    if st.button("❌ Deny", key=f"deny_{req['id']}"):
                        st.session_state[f"denying_{req['id']}"] = True
                with col_accept:
                    accept_open_key = f"accepting_{req['id']}"
                    if st.button("✅ Accept & set up a vote", key=f"accept_{req['id']}"):
                        st.session_state[accept_open_key] = True

                if st.session_state.get(f"denying_{req['id']}"):
                    st.write("---")
                    denial_reason = st.text_area(
                        "Reason (optional) -- shown to the player who submitted this",
                        key=f"deny_reason_{req['id']}", height=80,
                    )
                    col_deny_confirm, col_deny_cancel = st.columns(2)
                    with col_deny_confirm:
                        if st.button("Confirm Deny", key=f"deny_confirm_{req['id']}", type="primary"):
                            supabase.table("feature_requests").update({
                                "status": "denied",
                                "reviewed_by": user_id,
                                "reviewed_at": datetime.now(timezone.utc).isoformat(),
                                "denial_reason": denial_reason.strip() or None,
                            }).eq("id", req["id"]).execute()
                            st.session_state[f"denying_{req['id']}"] = False
                            st.success("Request denied -- the player has been notified.")
                            st.rerun()
                    with col_deny_cancel:
                        if st.button("Cancel", key=f"deny_cancel_{req['id']}"):
                            st.session_state[f"denying_{req['id']}"] = False
                            st.rerun()

                if st.session_state.get(f"accepting_{req['id']}"):
                    st.write("---")
                    result = _poll_options_form(
                        f"accept_form_{req['id']}",
                        default_title=req["title"],
                        default_description=req.get("description") or "",
                    )
                    if result:
                        title, description, options, auto_close, closes_at = result
                        poll_row = supabase.table("polls").insert({
                            "title": title,
                            "description": description,
                            "request_id": req["id"],
                            "created_by": user_id,
                            "auto_close": auto_close,
                            "closes_at": closes_at,
                        }).execute().data[0]
                        supabase.table("poll_options").insert([
                            {"poll_id": poll_row["id"], "label": opt, "sort_order": i}
                            for i, opt in enumerate(options)
                        ]).execute()
                        supabase.table("feature_requests").update({
                            "status": "accepted",
                            "reviewed_by": user_id,
                            "reviewed_at": datetime.now(timezone.utc).isoformat(),
                            "poll_id": poll_row["id"],
                        }).eq("id", req["id"]).execute()
                        st.session_state[accept_open_key] = False
                        st.success("Vote is live.")
                        st.rerun()

    st.write("---")
    st.subheader("➕ Create a New Vote")
    st.caption("Not tied to a player's request -- use this for things like payout split decisions.")
    new_vote_result = _poll_options_form("new_vote")
    if new_vote_result:
        title, description, options, auto_close, closes_at = new_vote_result
        poll_row = supabase.table("polls").insert({
            "title": title,
            "description": description,
            "request_id": None,
            "created_by": user_id,
            "auto_close": auto_close,
            "closes_at": closes_at,
        }).execute().data[0]
        supabase.table("poll_options").insert([
            {"poll_id": poll_row["id"], "label": opt, "sort_order": i}
            for i, opt in enumerate(options)
        ]).execute()
        st.success("Vote is live.")
        st.rerun()

    st.write("---")
    st.subheader("🗳️ Open Votes")
    open_polls = supabase.table("polls").select("*").eq("status", "open").order("created_at", desc=True).execute().data or []

    if not open_polls:
        st.caption("No votes are currently open.")
    else:
        _open_options_by_poll, _open_tally_by_poll = _batch_poll_data(open_polls)
        for poll in open_polls:
            options = _open_options_by_poll.get(poll["id"], [])
            tally = _open_tally_by_poll.get(poll["id"], {})
            total_votes = sum(tally.values())

            with st.container(border=True):
                st.markdown(f"**{poll['title']}**")
                if poll.get("description"):
                    st.caption(poll["description"])
                if poll["auto_close"] and poll.get("closes_at"):
                    closes_dt = datetime.fromisoformat(poll["closes_at"]).astimezone(ZoneInfo("America/New_York"))
                    st.caption(f"Closes automatically {closes_dt:%b %d, %Y %I:%M %p %Z}")
                else:
                    st.caption("Closes manually -- no time limit set")

                for opt in options:
                    count = tally.get(opt["id"], 0)
                    pct = (count / total_votes * 100) if total_votes else 0
                    st.write(f"{opt['label']} — {count} vote(s)")
                    st.progress(pct / 100)

                st.caption(f"{total_votes} total vote(s) so far")

                if st.button("🏁 Close Now", key=f"close_confirm_{poll['id']}"):
                    st.session_state[f"confirm_close_{poll['id']}"] = True

                if st.session_state.get(f"confirm_close_{poll['id']}"):
                    st.warning("This ends voting immediately and can't be undone. Close this vote now?")
                    col_yes, col_no = st.columns(2)
                    with col_yes:
                        if st.button("Yes, close it", key=f"close_yes_{poll['id']}", type="primary"):
                            winner_option_id = None
                            if tally:
                                winner_option_id = max(tally.items(), key=lambda kv: kv[1])[0]
                            supabase.table("polls").update({
                                "status": "closed",
                                "closed_at": datetime.now(timezone.utc).isoformat(),
                                "result_option_id": winner_option_id,
                            }).eq("id", poll["id"]).execute()
                            st.session_state[f"confirm_close_{poll['id']}"] = False
                            st.rerun()
                    with col_no:
                        if st.button("Cancel", key=f"close_no_{poll['id']}"):
                            st.session_state[f"confirm_close_{poll['id']}"] = False
                            st.rerun()

    st.write("---")
    st.subheader("📜 Past Votes")
    closed_polls = supabase.table("polls").select("*").eq("status", "closed").order("closed_at", desc=True).limit(20).execute().data or []

    if not closed_polls:
        st.caption("No votes have closed yet.")
    else:
        _closed_options_by_poll, _closed_tally_by_poll = _batch_poll_data(closed_polls)
        for poll in closed_polls:
            options = _closed_options_by_poll.get(poll["id"], [])
            tally = _closed_tally_by_poll.get(poll["id"], {})
            winning_label = "No votes were cast"
            for opt in options:
                if opt["id"] == poll.get("result_option_id"):
                    winning_label = opt["label"]
                    break

            with st.expander(f"{poll['title']} — winner: {winning_label}"):
                for opt in options:
                    count = tally.get(opt["id"], 0)
                    marker = "🏆 " if opt["id"] == poll.get("result_option_id") else ""
                    st.write(f"{marker}{opt['label']} — {count} vote(s)")

with tab_leagues:
    # 17b. EDIT LEAGUE -- any admin of CURRENT_LEAGUE can rename it and edit
    # its current season's settings (picks per week, which sports it syncs
    # from, default pick-lock). Season length is the one field locked to
    # the account's global super admin, since changing it can add or
    # remove weeks that already have games or picks scheduled -- mirrors
    # update_league_settings()'s own server-side gating exactly.
    st.subheader("✏️ Edit " + CURRENT_LEAGUE["name"])
    _edit_season = get_current_season()
    if not _edit_season:
        st.error("No current season for this league.")
    else:
        _edit_name = st.text_input("League name:", value=CURRENT_LEAGUE["name"], key=f"edit_league_name_{CURRENT_LEAGUE_ID}")
        _edit_league_row = supabase.table("leagues").select("tiebreaker_rules, custom_rules_text, rules_pdf_url").eq("id", CURRENT_LEAGUE_ID).maybe_single().execute().data or {}
        _edit_tiebreaker_current = _edit_league_row.get("tiebreaker_rules") or []

        _edit_format_label = st.radio(
            "League format:", options=["📅 Full Season", "🏆 Playoff Bracket"],
            index=0 if _edit_season.get("league_format", "season") == "season" else 1,
            key=f"edit_league_format_{CURRENT_LEAGUE_ID}", horizontal=True,
        )
        _edit_league_format = "season" if _edit_format_label == "📅 Full Season" else "playoff_bracket"
        if _edit_league_format == "playoff_bracket":
            st.caption("Turns on the bracket view on the Picks tab, and limits this league to a single sport below instead of syncing both.")
        else:
            st.caption("What every league looks like today -- weekly picks, no bracket view, sync one or both sports below.")

        st.markdown("**Current Season**")
        st.caption("These apply to the season already in progress — changing them doesn't touch past weeks' games or picks.")

        _edit_mode_label = st.radio(
            "Picks per week:", options=["Exactly N games", "Every game"],
            index=0 if _edit_season.get("pick_count_mode", "exact") == "exact" else 1,
            key=f"edit_league_pick_mode_{CURRENT_LEAGUE_ID}", horizontal=True,
        )
        _edit_pick_mode = "exact" if _edit_mode_label == "Exactly N games" else "all"
        _edit_pick_exact = st.number_input(
            'Games per week (if "Exactly N games"):', min_value=1,
            value=int(_edit_season.get("pick_count_exact") or 7), key=f"edit_league_pick_exact_{CURRENT_LEAGUE_ID}",
        )

        _edit_sync_current = _edit_season.get("sync_leagues") or ["NFL", "CFB"]
        if _edit_league_format == "playoff_bracket":
            _edit_sport_label = st.radio(
                "Sport:", options=["🎓 CFB Playoffs", "🏈 NFL Playoffs"],
                index=1 if (_edit_sync_current and _edit_sync_current[0] == "NFL") else 0,
                key=f"edit_league_sport_{CURRENT_LEAGUE_ID}", horizontal=True,
            )
            st.caption("A bracket only makes sense for one sport at a time.")
            _edit_sync_nfl = _edit_sport_label == "🏈 NFL Playoffs"
            _edit_sync_cfb = not _edit_sync_nfl
        else:
            _edit_sync_nfl = st.checkbox("🏈 NFL", value="NFL" in _edit_sync_current, key=f"edit_league_sync_nfl_{CURRENT_LEAGUE_ID}")
            _edit_sync_cfb = st.checkbox("🎓 College Football", value="CFB" in _edit_sync_current, key=f"edit_league_sync_cfb_{CURRENT_LEAGUE_ID}")

        _edit_grading_label = st.radio(
            "Grading method:", options=["Against the Spread", "Straight-Up Winner"],
            index=0 if _edit_season.get("grading_method", "spread") == "spread" else 1,
            key=f"edit_league_grading_{CURRENT_LEAGUE_ID}", horizontal=True,
        )
        _edit_grading_method = "spread" if _edit_grading_label == "Against the Spread" else "straight_up"
        if _edit_grading_method == "straight_up":
            st.caption("Just pick who wins -- no spread shown, and a game can be picked before a line even exists.")
        else:
            st.caption("Picks are graded against the line, same as a regular pool.")

        _edit_lock_offset_val = _edit_season.get("default_lock_offset_minutes")
        _edit_lock_offset_str = st.text_input(
            "Default pick-lock (minutes before kickoff, optional):",
            value="" if _edit_lock_offset_val is None else str(_edit_lock_offset_val),
            key=f"edit_league_lock_offset_{CURRENT_LEAGUE_ID}",
        )

        st.markdown("**Season Length**")
        if IS_SUPER_ADMIN:
            st.caption("Changing this can add or remove weeks that may already have games or picks scheduled.")
            _edit_season_weeks = st.number_input(
                "Number of weeks this season runs:", min_value=1,
                value=int(_edit_season.get("season_weeks") or 16), key=f"edit_league_season_weeks_{CURRENT_LEAGUE_ID}",
            )
        else:
            st.caption("🔒 Only the account's super admin can change this, since it can add or remove weeks that may already have games or picks scheduled.")
            st.number_input(
                "Number of weeks this season runs:", min_value=1,
                value=int(_edit_season.get("season_weeks") or 16), key=f"edit_league_season_weeks_locked_{CURRENT_LEAGUE_ID}", disabled=True,
            )
            _edit_season_weeks = None

        st.markdown("**💰 Pool & Payouts**")
        st.caption(
            "Tracks how much is in the pool from players marked paid (see Player Payment "
            "Status below), and how it splits by finishing place. Leave the buy-in at $0 to "
            "not track a pool for this league."
        )
        _edit_buyin = st.number_input(
            "Buy-in per player ($):", min_value=0.0, step=5.0, format="%.2f",
            value=float(_edit_season.get("buyin_amount") or 0), key=f"edit_league_buyin_{CURRENT_LEAGUE_ID}",
        )

        _payout_mode_labels = {
            "winner_take_all": "Winner takes all",
            "top_2": "Top 2 (1st & 2nd)",
            "top_3": "Top 3 (1st, 2nd & 3rd)",
        }
        _payout_mode_keys = list(_payout_mode_labels.keys())
        _current_payout_mode = _edit_season.get("payout_mode") or "winner_take_all"
        _edit_payout_mode_label = st.radio(
            "Payout structure:",
            options=[_payout_mode_labels[k] for k in _payout_mode_keys],
            index=_payout_mode_keys.index(_current_payout_mode) if _current_payout_mode in _payout_mode_keys else 0,
            key=f"edit_league_payout_mode_{CURRENT_LEAGUE_ID}", horizontal=True,
        )
        _edit_payout_mode = _payout_mode_keys[
            [_payout_mode_labels[k] for k in _payout_mode_keys].index(_edit_payout_mode_label)
        ]

        # Each place is independently either a straight percentage of the
        # pool or a flat dollar amount -- a flat place always pays exactly
        # that amount, and the percentage places split 100% of whatever's
        # left over after every flat place's amount is subtracted, not
        # 100% of the whole pool. _render_payout_place handles one place
        # at a time so all three modes share the same widget instead of
        # each hand-rolling their own.
        _edit_payout_type_2 = "pct"
        _edit_payout_pct_2 = None
        _edit_payout_flat_2 = None
        _edit_payout_type_3 = "pct"
        _edit_payout_pct_3 = None
        _edit_payout_flat_3 = None

        if _edit_payout_mode == "winner_take_all":
            _p1_in_mode = _current_payout_mode == "winner_take_all"
            _edit_payout_type_1, _edit_payout_pct_1, _edit_payout_flat_1 = _render_payout_place(
                "1st place:", f"edit_league_place1_{CURRENT_LEAGUE_ID}",
                (_edit_season.get("payout_type_1") or "pct") if _p1_in_mode else "pct",
                float(_edit_season.get("payout_pct_1") or 100) if _p1_in_mode else 100.0,
                float(_edit_season.get("payout_flat_1") or 0) if _p1_in_mode else 0.0,
                fixed_pct=100.0,
            )
            _pct_total = _edit_payout_pct_1 if _edit_payout_type_1 == "pct" else 0.0
            _has_pct_places = _edit_payout_type_1 == "pct"
        elif _edit_payout_mode == "top_2":
            _p_in_mode = _current_payout_mode == "top_2"
            col_p1, col_p2 = st.columns(2)
            with col_p1:
                _edit_payout_type_1, _edit_payout_pct_1, _edit_payout_flat_1 = _render_payout_place(
                    "1st place:", f"edit_league_place1_{CURRENT_LEAGUE_ID}",
                    (_edit_season.get("payout_type_1") or "pct") if _p_in_mode else "pct",
                    float(_edit_season.get("payout_pct_1") or 70) if _p_in_mode else 70.0,
                    float(_edit_season.get("payout_flat_1") or 0) if _p_in_mode else 0.0,
                )
            with col_p2:
                _edit_payout_type_2, _edit_payout_pct_2, _edit_payout_flat_2 = _render_payout_place(
                    "2nd place:", f"edit_league_place2_{CURRENT_LEAGUE_ID}",
                    (_edit_season.get("payout_type_2") or "pct") if _p_in_mode else "pct",
                    float(_edit_season.get("payout_pct_2") or 30) if _p_in_mode else 30.0,
                    float(_edit_season.get("payout_flat_2") or 0) if _p_in_mode else 0.0,
                )
            _pct_total = sum(
                v for t, v in [(_edit_payout_type_1, _edit_payout_pct_1), (_edit_payout_type_2, _edit_payout_pct_2)]
                if t == "pct"
            )
            _has_pct_places = _edit_payout_type_1 == "pct" or _edit_payout_type_2 == "pct"
            _render_pct_total_caption(_pct_total, _has_pct_places)
        else:
            _p_in_mode = _current_payout_mode == "top_3"
            _has_top3_saved = _p_in_mode and _edit_season.get("payout_pct_1") is not None
            col_p1, col_p2, col_p3 = st.columns(3)
            with col_p1:
                _edit_payout_type_1, _edit_payout_pct_1, _edit_payout_flat_1 = _render_payout_place(
                    "1st place:", f"edit_league_place1_{CURRENT_LEAGUE_ID}",
                    (_edit_season.get("payout_type_1") or "pct") if _p_in_mode else "pct",
                    float(_edit_season.get("payout_pct_1")) if _has_top3_saved else 75.0,
                    float(_edit_season.get("payout_flat_1") or 0) if _p_in_mode else 0.0,
                )
            with col_p2:
                _edit_payout_type_2, _edit_payout_pct_2, _edit_payout_flat_2 = _render_payout_place(
                    "2nd place:", f"edit_league_place2_{CURRENT_LEAGUE_ID}",
                    (_edit_season.get("payout_type_2") or "pct") if _p_in_mode else "pct",
                    float(_edit_season.get("payout_pct_2") or 0) if _has_top3_saved else 18.75,
                    float(_edit_season.get("payout_flat_2") or 0) if _p_in_mode else 0.0,
                )
            with col_p3:
                _edit_payout_type_3, _edit_payout_pct_3, _edit_payout_flat_3 = _render_payout_place(
                    "3rd place:", f"edit_league_place3_{CURRENT_LEAGUE_ID}",
                    (_edit_season.get("payout_type_3") or "pct") if _p_in_mode else "pct",
                    float(_edit_season.get("payout_pct_3") or 0) if _has_top3_saved else 6.25,
                    float(_edit_season.get("payout_flat_3") or 0) if _p_in_mode else 0.0,
                )
            _pct_total = sum(
                v for t, v in [
                    (_edit_payout_type_1, _edit_payout_pct_1),
                    (_edit_payout_type_2, _edit_payout_pct_2),
                    (_edit_payout_type_3, _edit_payout_pct_3),
                ]
                if t == "pct"
            )
            _has_pct_places = "pct" in (_edit_payout_type_1, _edit_payout_type_2, _edit_payout_type_3)
            _render_pct_total_caption(_pct_total, _has_pct_places)

        if _edit_buyin > 0:
            _edit_pool_preview = compute_pool_summary(
                {
                    "buyin_amount": _edit_buyin, "payout_mode": _edit_payout_mode,
                    "payout_type_1": _edit_payout_type_1, "payout_type_2": _edit_payout_type_2, "payout_type_3": _edit_payout_type_3,
                    "payout_pct_1": _edit_payout_pct_1, "payout_pct_2": _edit_payout_pct_2, "payout_pct_3": _edit_payout_pct_3,
                    "payout_flat_1": _edit_payout_flat_1, "payout_flat_2": _edit_payout_flat_2, "payout_flat_3": _edit_payout_flat_3,
                },
                get_league_players(CURRENT_LEAGUE_ID),
            )
            if _edit_pool_preview:
                _preview_now_bits = format_payout_bits(_edit_pool_preview["payouts_now"])
                _preview_full_bits = format_payout_bits(_edit_pool_preview["payouts_full"])
                _preview_free_note = (
                    f" ({_edit_pool_preview['free_play_count']} on a free play, not counted)"
                    if _edit_pool_preview["free_play_count"] else ""
                )
                st.caption(
                    f"Right now: **${_edit_pool_preview['collected']:,.2f}** collected "
                    f"({_edit_pool_preview['paid_count']} of {_edit_pool_preview['total_count']} paid){_preview_free_note} → {_preview_now_bits}."
                )
                st.caption(
                    f"If everyone pays: **${_edit_pool_preview['target']:,.2f}** total → {_preview_full_bits}."
                )

        st.markdown("**🏆 Tiebreaker (season-end)**")
        st.caption(
            "Resolves ties in the final season standings once the last week is fully graded — "
            "no need to close the league out first."
        )
        _edit_tiebreaker_rules = render_tiebreaker_picker(f"edit_league_{CURRENT_LEAGUE_ID}", _edit_tiebreaker_current)

        st.markdown("**📜 League Rules**")
        st.caption(
            "Free-form house rules shown on the Rules & Notices page, alongside an "
            "auto-generated summary of this league's actual settings (pick format, payout, "
            "tiebreaker, etc.) -- this is just for anything those settings don't already say, "
            "like conduct or payment-deadline rules."
        )
        _edit_rules_text_key = f"edit_league_custom_rules_{CURRENT_LEAGUE_ID}"
        render_text_file_uploader(f"edit_league_rules_{CURRENT_LEAGUE_ID}", _edit_rules_text_key)
        render_rules_pdf_manager(supabase, CURRENT_LEAGUE_ID, _edit_rules_text_key, _edit_league_row.get("rules_pdf_url"))
        _edit_custom_rules_text = st.text_area(
            "Rules text (optional):", value=_edit_league_row.get("custom_rules_text") or "",
            key=_edit_rules_text_key, height=150,
        )

        if st.button("Save Changes", key="save_league_settings_btn"):
            _lock_offset_str_stripped = _edit_lock_offset_str.strip()
            _edit_lock_offset_minutes = None
            if not _edit_name.strip():
                st.error("League name cannot be blank.")
            elif not _edit_sync_nfl and not _edit_sync_cfb:
                st.error("Pick at least one league to sync games from.")
            elif _lock_offset_str_stripped and not _lock_offset_str_stripped.lstrip("-").isdigit():
                st.error("Default pick-lock must be a whole number of minutes.")
            else:
                if _lock_offset_str_stripped:
                    _edit_lock_offset_minutes = int(_lock_offset_str_stripped)
                _edit_sync_list = []
                if _edit_sync_nfl:
                    _edit_sync_list.append("NFL")
                if _edit_sync_cfb:
                    _edit_sync_list.append("CFB")
                try:
                    supabase.rpc("update_league_settings", {
                        "p_league_id": CURRENT_LEAGUE_ID,
                        "p_name": _edit_name.strip(),
                        "p_pick_count_mode": _edit_pick_mode,
                        "p_pick_count_exact": int(_edit_pick_exact),
                        "p_sync_leagues": _edit_sync_list,
                        "p_default_lock_offset_minutes": _edit_lock_offset_minutes,
                        "p_season_weeks": int(_edit_season_weeks) if _edit_season_weeks is not None else None,
                        "p_tiebreaker_rules": _edit_tiebreaker_rules,
                        "p_buyin_amount": float(_edit_buyin) if _edit_buyin > 0 else None,
                        "p_payout_mode": _edit_payout_mode,
                        "p_payout_type_1": _edit_payout_type_1,
                        "p_payout_type_2": _edit_payout_type_2,
                        "p_payout_type_3": _edit_payout_type_3,
                        "p_payout_pct_1": float(_edit_payout_pct_1) if _edit_payout_pct_1 is not None else None,
                        "p_payout_pct_2": float(_edit_payout_pct_2) if _edit_payout_pct_2 is not None else None,
                        "p_payout_pct_3": float(_edit_payout_pct_3) if _edit_payout_pct_3 is not None else None,
                        "p_payout_flat_1": float(_edit_payout_flat_1) if _edit_payout_flat_1 is not None else None,
                        "p_payout_flat_2": float(_edit_payout_flat_2) if _edit_payout_flat_2 is not None else None,
                        "p_payout_flat_3": float(_edit_payout_flat_3) if _edit_payout_flat_3 is not None else None,
                        "p_league_format": _edit_league_format,
                        "p_grading_method": _edit_grading_method,
                    }).execute()
                    supabase.rpc("update_league_rules", {
                        "p_league_id": CURRENT_LEAGUE_ID,
                        "p_custom_rules_text": _edit_custom_rules_text.strip() or None,
                    }).execute()
                    st.success("League settings saved!")
                    st.rerun()
                except Exception as e:
                    st.error(f"Database error: {e}")

    st.write("---")

    # 18. LEAGUES -- super-admin only. Create new leagues, see every league
    # with its invite code (and an SMS link to share it), and manage each
    # one's roster with a promote/demote-admin toggle -- this is what makes
    # handing a specific league's admin tools to someone else possible.
    if not IS_SUPER_ADMIN:
        st.info("Only a super admin can create leagues or manage another league's roster from here.")
    else:
        st.caption(f"🌐 **Super Admin Tools** -- these settings affect every league, not just {CURRENT_LEAGUE['name']}.")
        st.subheader("🏈 Leagues")
        st.caption(
            "As super admin you can see and manage every league. Once a league has its own admin, "
            "you'll still be able to step in here if needed."
        )

        with st.expander("➕ Create a League"):
            new_league_name = st.text_input("League name:", key="new_league_name", placeholder="e.g. Downtown Dynasty")
            st.markdown("**🏆 Tiebreaker (season-end)**")
            _new_league_tiebreaker_rules = render_tiebreaker_picker("new_league", [])
            st.markdown("**📜 League Rules (optional)**")
            render_text_file_uploader("new_league_rules", "new_league_rules_text")
            _new_league_rules_text = st.text_area(
                "Shown on the Rules & Notices page -- can also be added/edited later from Edit League.",
                key="new_league_rules_text", height=100,
            )
            if st.button("Create League", key="create_league_btn"):
                if not new_league_name.strip():
                    st.error("Enter a league name.")
                else:
                    try:
                        _new_league_resp = supabase.rpc("create_league", {
                            "p_name": new_league_name.strip(),
                            "p_tiebreaker_rules": _new_league_tiebreaker_rules,
                        }).execute()
                        _new_league_id = _new_league_resp.data
                        if _new_league_id and _new_league_rules_text.strip():
                            supabase.rpc("update_league_rules", {
                                "p_league_id": _new_league_id,
                                "p_custom_rules_text": _new_league_rules_text.strip(),
                            }).execute()
                        st.success(f"Created **{new_league_name.strip()}**! Switch to it above to set up its first season.")
                        st.rerun()
                    except Exception as e:
                        st.error(f"Database error: {e}")

        st.write("---")

        all_leagues = supabase.table("leagues").select("id, name, invite_code").order("name").execute().data or []
        for lg in all_leagues:
            member_rows = (
                supabase.table("league_members").select("user_id, role").eq("league_id", lg["id"]).execute().data or []
            )
            with st.container(border=True):
                st.markdown(f"**{lg['name']}** · {len(member_rows)} member(s)")
                st.code(lg["invite_code"])
                invite_message = (
                    f"Join my {lg['name']} pick'em league! Download the app at "
                    f"https://sgafootballcentral.github.io/pick7-football-pool/ and enter invite code "
                    f"{lg['invite_code']} to join."
                )
                st.link_button("📱 Send via Text", f"sms:?body={url_quote(invite_message)}")

                with st.expander(f"Manage {lg['name']}'s roster"):
                    league_roster = get_league_players(lg["id"], order_by="username")
                    role_by_user_id = {m["user_id"]: m["role"] for m in member_rows}
                    if not league_roster:
                        st.caption("No members yet.")
                    else:
                        for member_player in league_roster:
                            member_role = role_by_user_id.get(member_player["id"], "player")
                            col_name, col_role, col_toggle = st.columns([3, 2, 2])
                            col_name.write(member_player["username"])
                            col_role.write("👑 Admin" if member_role == "admin" else "Player")
                            new_role = "player" if member_role == "admin" else "admin"
                            toggle_label = "Remove Admin" if member_role == "admin" else "Make Admin"
                            if col_toggle.button(toggle_label, key=f"toggle_admin_{lg['id']}_{member_player['id']}"):
                                supabase.table("league_members").update({"role": new_role}).eq(
                                    "league_id", lg["id"]
                                ).eq("user_id", member_player["id"]).execute()
                                st.rerun()

                st.write("")
                if st.button(f"🗑️ Delete {lg['name']}", key=f"delete_league_btn_{lg['id']}"):
                    _del_seasons = supabase.table("seasons").select("id").eq("league_id", lg["id"]).execute().data or []
                    _del_season_ids = [s["id"] for s in _del_seasons]
                    _del_games_count = 0
                    _del_picks_count = 0
                    if _del_season_ids:
                        _del_games_count = supabase.table("games").select("id", count="exact", head=True).in_("season_id", _del_season_ids).execute().count or 0
                        _del_picks_count = supabase.table("picks").select("id", count="exact", head=True).in_("season_id", _del_season_ids).execute().count or 0
                    _del_chat_count = supabase.table("chat_messages").select("id", count="exact", head=True).eq("league_id", lg["id"]).execute().count or 0
                    st.session_state.pending_league_delete = {
                        "league_id": lg["id"],
                        "league_name": lg["name"],
                        "members_count": len(member_rows),
                        "seasons_count": len(_del_season_ids),
                        "games_count": _del_games_count,
                        "picks_count": _del_picks_count,
                        "chat_count": _del_chat_count,
                        "step": "explain",
                    }
                    st.rerun()

        st.write("---")

        # 18b. APP-WIDE NOTICE -- super admin only, same idea as League
        # Notice above but league_id is left null, which is what both the
        # PWA and app.py treat as "show to every player in every league."
        st.subheader("📢 App-Wide Notice")
        st.caption(
            "Same idea, but shows to every player across every league -- for things like "
            "\"the site will be down for maintenance Saturday morning.\""
        )

        try:
            _appwide_notice_row = supabase.table("admin_notices").select("*") \
                .is_("league_id", "null").eq("active", True) \
                .order("created_at", desc=True).limit(1).maybe_single().execute().data
        except Exception:
            _appwide_notice_row = None

        if _appwide_notice_row:
            _aw_dt = datetime.fromisoformat(_appwide_notice_row["created_at"].replace("Z", "+00:00"))
            _aw_est = _aw_dt.astimezone(ZoneInfo("America/New_York"))
            _aw_str = _aw_est.strftime("%a %m/%d %I:%M %p ET").replace(" 0", " ")
            st.info(f"📢 Posted {_aw_str}: \"{md_hard_breaks(_appwide_notice_row['message'])}\"")
            if st.button("Remove notice", key="remove_appwide_notice"):
                supabase.table("admin_notices").update({"active": False}).eq("id", _appwide_notice_row["id"]).execute()
                st.success("Notice removed.")
                st.rerun()
        else:
            st.caption("⚪ No app-wide notice currently posted.")

        with st.expander("Post an app-wide notice"):
            new_appwide_notice_msg = st.text_area(
                "Message", key="appwide_notice_text",
                value=_appwide_notice_row["message"] if _appwide_notice_row else "",
                placeholder="e.g. Site maintenance Saturday 9-10 AM ET -- picks may be briefly unavailable.",
            )
            if st.button("📢 Post Notice", key="post_appwide_notice", type="primary"):
                if not new_appwide_notice_msg.strip():
                    st.error("Message can't be empty.")
                else:
                    supabase.table("admin_notices").update({"active": False}) \
                        .is_("league_id", "null").eq("active", True).execute()
                    supabase.table("admin_notices").insert({
                        "league_id": None, "message": new_appwide_notice_msg.strip(), "created_by": user_id,
                    }).execute()
                    st.success("App-wide notice posted.")
                    st.rerun()

    if st.session_state.get("pending_league_delete"):
        confirm_delete_league(st.session_state.pending_league_delete)
