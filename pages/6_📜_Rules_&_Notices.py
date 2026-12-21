import streamlit as st
import functools
from supabase import create_client, Client
from datetime import datetime
from zoneinfo import ZoneInfo

# pages/*.py scripts don't reliably get the repo root on sys.path the way
# the main app.py entrypoint does (see pages/1_Admin.py for the production
# issue this works around) -- add it explicitly so the sibling shared.py
# module is always importable regardless of how/where Streamlit executes
# this page.
import os
import sys
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from shared import (
    remember_session_in_browser, forget_session_in_browser,
    get_current_season as _shared_get_current_season,
    get_current_season_id as _shared_get_current_season_id,
    get_user_leagues as _shared_get_user_leagues,
    is_league_admin as _shared_is_league_admin,
    is_global_super_admin as _shared_is_global_super_admin,
    get_league_players as _shared_get_league_players,
    compute_pool_summary,
    format_payout_bits,
    derive_home_away_names,
    md_hard_breaks,
    render_text_file_uploader,
    render_rules_pdf_manager,
    TIEBREAKER_LABELS,
    TIEBREAKER_DESCRIPTIONS,
)

SUPABASE_URL = st.secrets.get("SUPABASE_URL")
SUPABASE_KEY = st.secrets.get("SUPABASE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    st.error("Missing critical Supabase connection variables in Streamlit Secrets.")
    st.stop()

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


# lru_cache here is safe specifically because Streamlit redefines this
# function (a fresh, empty cache) on every single script rerun -- see
# get_current_season's own docstring in shared.py for why that would be
# unsafe across reruns.
@functools.lru_cache(maxsize=None)
def get_current_season():
    return _shared_get_current_season(supabase, CURRENT_LEAGUE_ID)


@functools.lru_cache(maxsize=None)
def get_current_season_id():
    return _shared_get_current_season_id(supabase, CURRENT_LEAGUE_ID)


def get_user_leagues(uid):
    return _shared_get_user_leagues(supabase, uid)


def is_league_admin(league_id, uid):
    return _shared_is_league_admin(supabase, league_id, uid)


def is_global_super_admin(uid):
    return _shared_is_global_super_admin(supabase, uid)


@functools.lru_cache(maxsize=None)
# Same reasoning as get_current_season() above -- memoizes repeat
# calls with the same league_id within this one run only.
def get_league_players(league_id):
    return _shared_get_league_players(supabase, league_id)


# Same "remember me" browser storage keys/helpers as every other page --
# see app.py for the full explanation.

if "user" not in st.session_state or not st.session_state.user:
    st.warning("Please log in on the home page first.")
    st.stop()

if st.session_state.get("access_token"):
    try:
        supabase.auth.set_session(st.session_state.access_token, st.session_state.refresh_token)
    except Exception:
        # Same fix as every other page: try one explicit refresh before
        # treating a set_session() failure as a genuine logout.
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

user = st.session_state.user

CURRENT_LEAGUE_ID = None
_rn_user_leagues = get_user_leagues(user.id)
if not _rn_user_leagues:
    st.warning("You're not part of a league yet. Join one from the home page first.")
    st.stop()
if len(_rn_user_leagues) == 1:
    _rn_current_league = _rn_user_leagues[0]
else:
    _rn_remembered_id = st.session_state.get("current_league_id")
    _rn_idx = next((i for i, l in enumerate(_rn_user_leagues) if l["id"] == _rn_remembered_id), 0)
    _rn_current_league = st.sidebar.selectbox(
        "League", options=_rn_user_leagues, index=_rn_idx,
        format_func=lambda l: l["name"], key="rn_league_selector",
    )
st.session_state["current_league_id"] = _rn_current_league["id"]
CURRENT_LEAGUE_ID = _rn_current_league["id"]

is_admin = is_league_admin(CURRENT_LEAGUE_ID, user.id)
IS_SUPER_ADMIN = is_global_super_admin(user.id)


def confirm_cancel_buttons(confirm_label, cancel_key=None):
    """Same Yes/Cancel button pair layout as Admin.py's confirm_* dialogs --
    kept as its own small copy here rather than importing across pages
    (Admin.py's filename isn't a clean import target), same convention
    this page already follows for its other small shared.py wrapper
    functions. Returns (confirm_clicked, cancel_clicked)."""
    col_yes, col_no = st.columns(2)
    with col_yes:
        confirm_clicked = st.button(confirm_label, type="primary", use_container_width=True)
    with col_no:
        cancel_clicked = st.button("Cancel", use_container_width=True, key=cancel_key)
    return confirm_clicked, cancel_clicked


@st.dialog("⚠️ Delete This Notice?")
def confirm_delete_notice(info):
    st.caption(info["scope"] + "  ·  " + info["dt_str"])
    st.write(md_hard_breaks(info["message"]))
    st.write("This permanently removes this notice from the history for everyone. This cannot be undone.")

    delete_clicked, cancel_clicked = confirm_cancel_buttons("Yes, delete")

    if delete_clicked:
        try:
            supabase.table("admin_notices").delete().eq("id", info["id"]).execute()
            st.session_state.pending_notice_delete = None
            st.rerun()
        except Exception as e:
            st.error(f"Database error: {e}")
    elif cancel_clicked:
        st.session_state.pending_notice_delete = None
        st.rerun()


st.title("📜 Rules & Notices")
st.caption(f"How {_rn_current_league['name']} works, plus a running history of every notice that's gone out.")

league_row = (
    supabase.table("leagues").select("name, tiebreaker_rules, custom_rules_text, rules_pdf_url")
    .eq("id", CURRENT_LEAGUE_ID).maybe_single().execute().data or {}
)
season = get_current_season()

# When an admin has written actual League Rules text below, show ONLY
# that -- showing both this auto-generated summary AND a hand-written
# one that restates the same settings in prose is confusing, not helpful
# (reported 2026-12-11). The auto summary still shows on its own for any
# league that hasn't written custom rules text yet, same as before.
_has_custom_rules = bool((league_row.get("custom_rules_text") or "").strip())

if not _has_custom_rules:
    st.subheader("🏈 How This League Works")

    if not season:
        st.info("No current season set up for this league yet.")
    else:
        _pick_mode = season.get("pick_count_mode", "exact")
        if _pick_mode == "all":
            st.write("🏈 **Picks:** Everyone picks every game each week.")
        else:
            st.write(f"🏈 **Picks:** Pick **{season.get('pick_count_exact') or 7}** games against the spread each week.")

        _sync = season.get("sync_leagues") or ["NFL", "CFB"]
        _sync_labels = {"NFL": "🏈 NFL", "CFB": "🎓 College Football"}
        st.write("🎮 **Games from:** " + ", ".join(_sync_labels.get(s, s) for s in _sync))

        st.write(f"📅 **Season length:** {season.get('season_weeks') or 16} weeks.")

        _lock_offset = season.get("default_lock_offset_minutes")
        if _lock_offset:
            st.write(f"🔒 **Picks lock:** {_lock_offset} minutes before kickoff by default (an admin can override this per week).")
        else:
            st.write("🔒 **Picks lock:** at kickoff by default (an admin can override this per week).")

        _pool_summary = compute_pool_summary(season, get_league_players(CURRENT_LEAGUE_ID))
        if _pool_summary:
            _now_bits = format_payout_bits(_pool_summary["payouts_now"])
            _full_bits = format_payout_bits(_pool_summary["payouts_full"])
            _free_note = (
                f" ({_pool_summary['free_play_count']} on a free play, not counted)"
                if _pool_summary["free_play_count"] else ""
            )
            st.write(f"💰 **Pool:** ${_pool_summary['buyin']:,.2f} buy-in per player.")
            st.write(
                f"Right now: **${_pool_summary['collected']:,.2f}** collected ({_pool_summary['paid_count']} of "
                f"{_pool_summary['total_count']} paid){_free_note} → {_now_bits}."
            )
            st.write(
                f"If everyone pays: **${_pool_summary['target']:,.2f}** total → {_full_bits}."
            )
        else:
            st.write("💰 **Pool:** This league isn't tracking a pool/payout.")

        _tb_rules = league_row.get("tiebreaker_rules") or []
        if not _tb_rules:
            st.write("🏆 **Tiebreaker:** None set -- players tied in the final standings share the placement.")
        else:
            st.write("🏆 **Tiebreaker (season-end), tried in this order until a tie breaks:**")
            _tb_configured_rows = (
                supabase.table("season_tiebreaker_games")
                .select("method, games(display_text, week_number)")
                .eq("season_id", get_current_season_id()).execute().data or []
            )
            _tb_game_by_method = {r["method"]: r.get("games") for r in _tb_configured_rows if r.get("games")}
            for _i, _method in enumerate(_tb_rules):
                _label = TIEBREAKER_LABELS.get(_method, _method)
                _desc = TIEBREAKER_DESCRIPTIONS.get(_method, "")
                _game_note = ""
                _tb_game = _tb_game_by_method.get(_method)
                if _tb_game:
                    _game_note = f" (keyed to Week {_tb_game['week_number']}: {_tb_game['display_text']})"
                st.write(f"{_i + 1}. **{_label}**{_game_note} — {_desc}")

st.write("---")

# ---------------------------------------------------------------------
# LEAGUE RULES -- free-form text an admin writes (Admin page, Edit
# League, or directly below), for anything the auto-generated settings
# summary above doesn't already cover (conduct, payment deadlines, etc).
# ---------------------------------------------------------------------
st.subheader("📋 League Rules")

_custom_rules = league_row.get("custom_rules_text") or ""
if _custom_rules.strip():
    st.markdown(md_hard_breaks(_custom_rules))
else:
    st.caption("No additional rules posted for this league yet.")

_rules_pdf_url = league_row.get("rules_pdf_url")
if _rules_pdf_url:
    st.link_button("📄 View Full Rules (PDF)", _rules_pdf_url)

if is_admin:
    with st.expander("✏️ Edit League Rules"):
        _rn_rules_text_key = f"rn_edit_rules_{CURRENT_LEAGUE_ID}"
        render_text_file_uploader(f"rn_rules_{CURRENT_LEAGUE_ID}", _rn_rules_text_key)
        render_rules_pdf_manager(supabase, CURRENT_LEAGUE_ID, _rn_rules_text_key, _rules_pdf_url)
        _rules_edit_input = st.text_area(
            "Rules text:", value=_custom_rules, key=_rn_rules_text_key, height=150,
        )
        if st.button("Save Rules", key="rn_save_rules_btn"):
            try:
                supabase.rpc("update_league_rules", {
                    "p_league_id": CURRENT_LEAGUE_ID,
                    "p_custom_rules_text": _rules_edit_input.strip() or None,
                }).execute()
                st.success("Rules saved.")
                st.rerun()
            except Exception as e:
                st.error(f"Database error: {e}")

st.write("---")

# ---------------------------------------------------------------------
# PAST NOTICES -- every notice ever posted for this league, plus every
# app-wide one, most recent first, regardless of whether it's still the
# "active" one. admin_notices rows are never deleted when replaced
# (just flipped to active=false -- see Admin.py's Post Notice buttons),
# so this is a complete history for free.
# ---------------------------------------------------------------------
st.subheader("📢 Past Notices")

_notice_rows = (
    supabase.table("admin_notices").select("id, league_id, message, active, created_at")
    .or_(f"league_id.is.null,league_id.eq.{CURRENT_LEAGUE_ID}")
    .order("created_at", desc=True).execute().data or []
)

# Batched (not one query per notice): every prior version of every notice
# shown above, grouped by notice_id. Each row is a snapshot of the message
# right before one edit, so ordering by edited_at desc within a notice_id
# reconstructs its version history newest-prior-version first.
_edits_by_notice = {}
if _notice_rows:
    _edit_rows = (
        supabase.table("admin_notice_edits").select("notice_id, previous_message, edited_at")
        .in_("notice_id", [n["id"] for n in _notice_rows])
        .order("edited_at", desc=True).execute().data or []
    )
    for _e in _edit_rows:
        _edits_by_notice.setdefault(_e["notice_id"], []).append(_e)

if not _notice_rows:
    st.caption("No notices have been posted yet.")
else:
    for _n in _notice_rows:
        _dt = datetime.fromisoformat(_n["created_at"].replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
        _dt_str = _dt.strftime("%a %m/%d/%Y %I:%M %p ET").replace(" 0", " ")
        _is_appwide = _n.get("league_id") is None
        _scope = "🌐 App-Wide" if _is_appwide else "🏈 This League"
        _active_tag = "  ·  🟢 Currently posted" if _n.get("active") else ""
        # Editing/deleting an app-wide notice affects every league, so
        # that's gated to a global super admin -- same split as who's
        # allowed to POST one in the first place (Admin.py's App-Wide
        # Notice section is already super-admin-only). This league's own
        # admin can edit/delete this league's own notices.
        _can_manage = (IS_SUPER_ADMIN if _is_appwide else is_admin)
        _editing_key = f"editing_notice_{_n['id']}"
        with st.container(border=True):
            st.caption(f"{_scope}  ·  {_dt_str}{_active_tag}")
            if st.session_state.get(_editing_key):
                _edit_notice_text = st.text_area(
                    "Edit message:", value=_n["message"], key=f"edit_notice_text_{_n['id']}", height=100,
                )
                col_save_notice, col_cancel_notice = st.columns(2)
                with col_save_notice:
                    if st.button("Save", key=f"save_notice_{_n['id']}", type="primary"):
                        try:
                            # Snapshot the OLD message before overwriting it, so
                            # "View edit history" below can show every prior
                            # version, not just the current one.
                            supabase.table("admin_notice_edits").insert({
                                "notice_id": _n["id"], "previous_message": _n["message"], "edited_by": user.id,
                            }).execute()
                            supabase.table("admin_notices").update(
                                {"message": _edit_notice_text.strip()}
                            ).eq("id", _n["id"]).execute()
                            st.session_state[_editing_key] = False
                            st.success("Notice updated.")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Database error: {e}")
                with col_cancel_notice:
                    if st.button("Cancel", key=f"cancel_edit_notice_{_n['id']}"):
                        st.session_state[_editing_key] = False
                        st.rerun()
            else:
                st.markdown(md_hard_breaks(_n["message"]))

                _history = _edits_by_notice.get(_n["id"], [])
                if _history:
                    with st.expander(f"🕘 Edit history ({len(_history)})"):
                        for _h in _history:
                            _h_dt = datetime.fromisoformat(_h["edited_at"].replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
                            _h_dt_str = _h_dt.strftime("%a %m/%d/%Y %I:%M %p ET").replace(" 0", " ")
                            st.caption(f"Said this until {_h_dt_str}:")
                            st.markdown(md_hard_breaks(_h["previous_message"]))
                            st.write("")

                if _can_manage:
                    col_edit_notice, col_delete_notice = st.columns(2)
                    with col_edit_notice:
                        if st.button("✏️ Edit", key=f"toggle_edit_notice_{_n['id']}"):
                            st.session_state[_editing_key] = True
                            st.rerun()
                    with col_delete_notice:
                        if st.button("🗑️ Delete from history", key=f"delete_notice_{_n['id']}"):
                            st.session_state.pending_notice_delete = {
                                "id": _n["id"], "scope": _scope, "dt_str": _dt_str, "message": _n["message"],
                            }
                            st.rerun()

if st.session_state.get("pending_notice_delete"):
    confirm_delete_notice(st.session_state.pending_notice_delete)
