# Extracted verbatim from pages/1_⚙️_Admin.py's `with tab_picks:` block
# (originally lines 1353-2044) as part of splitting that single
# 4,200+ line file into one module per tab for readability. This file's
# content is executed by Admin.py via exec(), in Admin.py's own module
# namespace -- NOT imported as a normal module -- so every name already
# defined in Admin.py before its tabs are created (supabase, st,
# CURRENT_LEAGUE_ID, the shared helper functions, etc.) is available here
# exactly as if this code had never been moved. That's also why the body
# below is untouched, byte-for-byte, from the original file: no
# reindentation, so none of its multi-line docstrings/HTML blocks could
# have been accidentally altered by the move.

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
