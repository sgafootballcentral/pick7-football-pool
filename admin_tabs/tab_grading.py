# Extracted verbatim from pages/1_⚙️_Admin.py's `with tab_grading:` block
# (originally lines 2047-2480) as part of splitting that single
# 4,200+ line file into one module per tab for readability. This file's
# content is executed by Admin.py via exec(), in Admin.py's own module
# namespace -- NOT imported as a normal module -- so every name already
# defined in Admin.py before its tabs are created (supabase, st,
# CURRENT_LEAGUE_ID, the shared helper functions, etc.) is available here
# exactly as if this code had never been moved. That's also why the body
# below is untouched, byte-for-byte, from the original file: no
# reindentation, so none of its multi-line docstrings/HTML blocks could
# have been accidentally altered by the move.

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
