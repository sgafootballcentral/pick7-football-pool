# Extracted verbatim from pages/1_⚙️_Admin.py's `with tab_setup:` block
# (originally lines 790-1350) as part of splitting that single
# 4,200+ line file into one module per tab for readability. This file's
# content is executed by Admin.py via exec(), in Admin.py's own module
# namespace -- NOT imported as a normal module -- so every name already
# defined in Admin.py before its tabs are created (supabase, st,
# CURRENT_LEAGUE_ID, the shared helper functions, etc.) is available here
# exactly as if this code had never been moved. That's also why the body
# below is untouched, byte-for-byte, from the original file: no
# reindentation, so none of its multi-line docstrings/HTML blocks could
# have been accidentally altered by the move.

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
