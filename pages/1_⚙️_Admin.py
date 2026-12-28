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
    get_league_players as _shared_get_league_players,
    fetch_all_rows as _shared_fetch_all_rows,
    compute_pool_summary,
    format_payout_bits,
    md_hard_breaks,
    render_text_file_uploader,
    render_rules_pdf_manager,
    render_notice_poster,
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

with open(os.path.join(_REPO_ROOT, "admin_tabs/tab_setup.py")) as _tab_src_f:
    _tab_src = _tab_src_f.read()
exec(compile(_tab_src, os.path.join(_REPO_ROOT, "admin_tabs/tab_setup.py"), "exec"))


with open(os.path.join(_REPO_ROOT, "admin_tabs/tab_picks.py")) as _tab_src_f:
    _tab_src = _tab_src_f.read()
exec(compile(_tab_src, os.path.join(_REPO_ROOT, "admin_tabs/tab_picks.py"), "exec"))


with open(os.path.join(_REPO_ROOT, "admin_tabs/tab_grading.py")) as _tab_src_f:
    _tab_src = _tab_src_f.read()
exec(compile(_tab_src, os.path.join(_REPO_ROOT, "admin_tabs/tab_grading.py"), "exec"))


with open(os.path.join(_REPO_ROOT, "admin_tabs/tab_players.py")) as _tab_src_f:
    _tab_src = _tab_src_f.read()
exec(compile(_tab_src, os.path.join(_REPO_ROOT, "admin_tabs/tab_players.py"), "exec"))


with open(os.path.join(_REPO_ROOT, "admin_tabs/tab_exports.py")) as _tab_src_f:
    _tab_src = _tab_src_f.read()
exec(compile(_tab_src, os.path.join(_REPO_ROOT, "admin_tabs/tab_exports.py"), "exec"))

with open(os.path.join(_REPO_ROOT, "admin_tabs/tab_requests.py")) as _tab_src_f:
    _tab_src = _tab_src_f.read()
exec(compile(_tab_src, os.path.join(_REPO_ROOT, "admin_tabs/tab_requests.py"), "exec"))

with open(os.path.join(_REPO_ROOT, "admin_tabs/tab_leagues.py")) as _tab_src_f:
    _tab_src = _tab_src_f.read()
exec(compile(_tab_src, os.path.join(_REPO_ROOT, "admin_tabs/tab_leagues.py"), "exec"))
