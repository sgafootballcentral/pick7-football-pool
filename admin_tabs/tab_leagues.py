# Extracted verbatim from pages/1_⚙️_Admin.py's `with tab_leagues:` block
# (originally lines 3799-4249) as part of splitting that single
# 4,200+ line file into one module per tab for readability. This file's
# content is executed by Admin.py via exec(), in Admin.py's own module
# namespace -- NOT imported as a normal module -- so every name already
# defined in Admin.py before its tabs are created (supabase, st,
# CURRENT_LEAGUE_ID, the shared helper functions, etc.) is available here
# exactly as if this code had never been moved. That's also why the body
# below is untouched, byte-for-byte, from the original file: no
# reindentation, so none of its multi-line docstrings/HTML blocks could
# have been accidentally altered by the move.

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
