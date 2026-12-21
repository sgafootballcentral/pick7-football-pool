# Extracted verbatim from pages/1_⚙️_Admin.py's `with tab_exports:` block
# (originally lines 2902-3516) as part of splitting that single
# 4,200+ line file into one module per tab for readability. This file's
# content is executed by Admin.py via exec(), in Admin.py's own module
# namespace -- NOT imported as a normal module -- so every name already
# defined in Admin.py before its tabs are created (supabase, st,
# CURRENT_LEAGUE_ID, the shared helper functions, etc.) is available here
# exactly as if this code had never been moved. That's also why the body
# below is untouched, byte-for-byte, from the original file: no
# reindentation, so none of its multi-line docstrings/HTML blocks could
# have been accidentally altered by the move.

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

                # Pre-fetch every week's games/picks in two batched queries
                # (one games query, one picks query, each filtered to all of
                # `weeks` at once via .in_()) instead of looping and issuing
                # a pair of per-week queries -- same data, same grouping
                # below, just without the N-weeks-times-2-round-trips cost.
                _season_id = get_current_season_id()
                all_games_rows = supabase.table("games").select("*").eq("season_id", _season_id).in_("week_number", weeks).execute().data or []
                all_picks_rows = supabase.table("picks").select("*").eq("season_id", _season_id).in_("week_number", weeks).execute().data or []

                week_game_numbers, week_games_by_id, week_picks = {}, {}, {}
                for wk in weeks:
                    games_this_week = [g for g in all_games_rows if g["week_number"] == wk]
                    week_game_numbers[wk] = compute_game_numbers(games_this_week)
                    week_games_by_id[wk] = {g["game_id"]: g for g in games_this_week}
                    week_picks[wk] = [pk for pk in all_picks_rows if pk["week_number"] == wk]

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

                # One batched query across every graded week instead of one
                # query per week -- same per-player win/loss totals, just
                # without a round-trip for each week in all_graded_weeks.
                season_totals = {}
                season_picks_rows = supabase.table("picks").select("user_id, result").eq("season_id", get_current_season_id()).in_("week_number", all_graded_weeks).execute().data or []
                for pk in season_picks_rows:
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
