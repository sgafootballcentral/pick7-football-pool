# Extracted verbatim from pages/1_⚙️_Admin.py's `with tab_players:` block
# (originally lines 2483-2899) as part of splitting that single
# 4,200+ line file into one module per tab for readability. This file's
# content is executed by Admin.py via exec(), in Admin.py's own module
# namespace -- NOT imported as a normal module -- so every name already
# defined in Admin.py before its tabs are created (supabase, st,
# CURRENT_LEAGUE_ID, the shared helper functions, etc.) is available here
# exactly as if this code had never been moved. That's also why the body
# below is untouched, byte-for-byte, from the original file: no
# reindentation, so none of its multi-line docstrings/HTML blocks could
# have been accidentally altered by the move.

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
