import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO

import aiohttp
import discord

from database.matches import (
    get_enabled_match_configs,
    get_match_for_recording,
    get_previous_player_brackets,
    mark_match_posted,
    reconcile_pending_rating_changes,
    save_match,
    set_recording_status_by_season_match,
)
from database.recording_integrations import get_recording_integration
from database.recording_audit import (
    append_recording_audit,
    get_room_recording_start_times,
)
from database.ratings import (
    get_cached_rating,
    load_rating_cache,
    upsert_observed_rating,
    upsert_online_ratings,
)
from database.discord_roles import get_active_season_linked_users
from database.seasons import (
    season_display_name,
    season_uses_linked_accounts,
    get_all_active_seasons,
    register_season_player,
)
from proavalon.vote_chart import build_vote_history_png
from utils.advanced_stats import m1_hammer_from_vote_history
from database.voting_metrics import final_third_fail_wrong_voters_from_live_data


class ProAvalonRatingTracker:
    """One authenticated socket for ratings plus automatic season matches."""

    SOCKET_URL = "wss://proavalon.com/socket.io/?EIO=4&transport=websocket"

    def __init__(self, scraper, bot=None) -> None:
        self.scraper = scraper
        self.bot = bot
        self._task = None
        self._stop_event = asyncio.Event()
        self._websocket = None
        self.connected = False
        self._reconnect_delay = 0
        self._games = {}
        self._room_rosters = {}
        self._tracked = {}  # room -> state
        self._current_room = None
        self._last_switch = 0.0
        self._finalizing = set()
        # Serializes room joins so an on-demand /current-match snapshot cannot
        # collide with the normal initial/final room inspections.
        self._room_action_lock = asyncio.Lock()
        self._snapshot_waiters: dict[int, asyncio.Future] = {}
        self._roster_waiters: dict[int, asyncio.Future] = {}
        # Rooms are inspected only after a game starts, when the 10-player
        # roster is locked. This prevents repeated join/leave spam.
        self._initially_inspected = set()
        self._final_visit_started = set()
        # A full public lobby is inspected once while it remains at ten so a
        # recorder can recognize replacement lobbies before their game starts.
        self._pregame_inspected = set()
        self._pregame_rosters = {}
        self._pregame_probe_room = None

        # Timing observed from ProAvalon's global game-list updates. This lets
        # the bot report game duration without needing private database access.
        # The first "Game in progress" update is treated as the start; the
        # first "Finished" update is treated as the end.
        self._game_started_at: dict[int, datetime] = {}
        self._game_finished_at: dict[int, datetime] = {}
        self._assassination_started_at: dict[int, datetime] = {}

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_forever(), name="proavalon-live-tracker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run_forever(self) -> None:
        cached = await load_rating_cache()
        print(f"Loaded {cached} persisted ProAvalon ratings.")
        while not self._stop_event.is_set():
            try:
                await self._listen_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(f"ProAvalon live socket disconnected: {type(error).__name__}: {error}")
            if self._stop_event.is_set():
                break
            delay = self._reconnect_delay
            if delay:
                print(f"Reconnecting to ProAvalon in {delay} second(s).")
                await asyncio.sleep(delay)
            self._reconnect_delay = (
                1 if self._reconnect_delay == 0
                else min(self._reconnect_delay * 2, 60)
            )

    async def _emit(self, event, *args):
        if self._websocket is None:
            return
        await self._websocket.send_str("42" + json.dumps([event, *args], separators=(",", ":")))

    async def _inspect_finished_room(self, room_id: int) -> bool:
        """Join one finished room and wait for its actual final game payload."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._snapshot_waiters[room_id] = future
        self._current_room = room_id
        try:
            await self._emit("join-room", room_id)
            try:
                data = await asyncio.wait_for(future, timeout=4.0)
            except asyncio.TimeoutError:
                print(
                    f"Final game-data timed out for room {room_id}; "
                    "the tracker will retry it."
                )
                return False
            return str((data or {}).get("phase") or "").casefold() == "finished"
        finally:
            await self._emit("leave-room", "")
            self._snapshot_waiters.pop(room_id, None)
            self._current_room = None

    async def _inspect_started_room(self, room_id: int) -> bool:
        """Join a started room and confirm its locked ten-player roster."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._roster_waiters[room_id] = future
        self._current_room = room_id
        try:
            await self._emit("join-room", room_id)
            try:
                names = await asyncio.wait_for(future, timeout=4.0)
            except asyncio.TimeoutError:
                print(
                    f"Initial roster timed out for room {room_id}; "
                    "the tracker will retry it."
                )
                return False
            return len(names or []) == 10
        finally:
            await self._emit("leave-room", "")
            self._roster_waiters.pop(room_id, None)
            self._current_room = None

    async def _room_rotator(self):
        """
        Inspect each 10-player game at most twice:

        1. Once after the game has actually started, to lock in the roster
           and pre-game ratings.
        2. Once after the global lobby reports Finished, to receive the
           cumulative final game-data (votes, roles, missions, shot, etc.).

        ProAvalon vote history is cumulative, so there is no reason to keep
        bouncing in and out of rooms during the match.
        """
        while (
            not self._stop_event.is_set()
            and self._websocket is not None
        ):
            existing_room_ids = set(self._games)

            # Forget IDs after rooms disappear. This also makes the tracker
            # safe if ProAvalon eventually reuses a room ID.
            self._initially_inspected.intersection_update(existing_room_ids)
            self._final_visit_started.intersection_update(existing_room_ids)
            for room_id in list(self._pregame_inspected):
                game = self._games.get(room_id)
                try:
                    count = int((game or {}).get("numOfPlayersInside", 0))
                except (TypeError, ValueError):
                    count = 0
                if not game or count != 10:
                    self._pregame_inspected.discard(room_id)
                    self._pregame_rosters.pop(room_id, None)

            # Final snapshots are the priority because finished rooms can be
            # destroyed once everybody leaves.
            final_room = None
            for room_id in list(self._tracked):
                game = self._games.get(room_id)
                if not game:
                    continue
                status = str(game.get("status") or "").casefold()
                if (
                    status == "finished"
                    and room_id not in self._final_visit_started
                    and room_id not in self._finalizing
                ):
                    final_room = room_id
                    break

            if final_room is not None:
                async with self._room_action_lock:
                    received_final = await self._inspect_finished_room(final_room)
                if received_final or final_room in self._finalizing:
                    self._final_visit_started.add(final_room)
                else:
                    # Do not permanently suppress this room merely because
                    # another simultaneous lobby or a reconnect delayed its
                    # final payload.
                    self._final_visit_started.discard(final_room)
                await asyncio.sleep(0.35)
                continue

            # Only inspect a candidate after the game starts. At that point
            # playersInGame is fixed, so a non-season room never needs to be
            # inspected again during that game.
            initial_room = None
            for room_id, game in self._games.items():
                if room_id in self._initially_inspected:
                    continue

                status = str(game.get("status") or "").casefold()
                if status != "game in progress":
                    continue

                try:
                    count = int(game.get("numOfPlayersInside", 0))
                    maximum = int(game.get("maxNumPlayers", 0))
                except (TypeError, ValueError):
                    continue

                if (
                    count == 10
                    and maximum == 10
                    and not game.get("passwordLocked", False)
                ):
                    initial_room = room_id
                    break

            if initial_room is not None:
                async with self._room_action_lock:
                    received_roster = await self._inspect_started_room(initial_room)
                if received_roster:
                    self._initially_inspected.add(initial_room)
                else:
                    self._initially_inspected.discard(initial_room)
                await asyncio.sleep(0.35)
                continue

            # Cache the roster of each full public pregame lobby. This is a
            # single join/leave per uninterrupted ten-player period, and lets
            # the external recorder hand off before a replacement game starts.
            pregame_room = None
            for room_id, game in self._games.items():
                if room_id in self._pregame_inspected:
                    continue
                status = str(game.get("status") or "").casefold()
                try:
                    count = int(game.get("numOfPlayersInside", 0))
                    maximum = int(game.get("maxNumPlayers", 0))
                except (TypeError, ValueError):
                    continue
                if (
                    count == 10
                    and maximum == 10
                    and not game.get("passwordLocked", False)
                    and status not in {"game in progress", "finished"}
                ):
                    pregame_room = room_id
                    break

            if pregame_room is not None:
                self._pregame_inspected.add(pregame_room)
                async with self._room_action_lock:
                    self._pregame_probe_room = pregame_room
                    self._current_room = pregame_room
                    try:
                        await self._emit("join-room", pregame_room)
                        await asyncio.sleep(1.25)
                        await self._emit("leave-room", "")
                    finally:
                        self._pregame_probe_room = None
                        self._current_room = None
                await asyncio.sleep(0.35)
                continue

            await asyncio.sleep(0.75)

    def _observe_game_timing(self, games: list[dict]) -> None:
        """Record start/end and likely assassination-start times from lobby updates."""
        now = datetime.now(timezone.utc)
        live_room_ids: set[int] = set()

        for game in games:
            if not isinstance(game, dict) or game.get("roomId") is None:
                continue
            try:
                room_id = int(game["roomId"])
            except (TypeError, ValueError):
                continue

            live_room_ids.add(room_id)
            status = str(game.get("status") or "").casefold()

            if status == "game in progress":
                self._game_started_at.setdefault(room_id, now)

                # In standard Avalon, three successful missions lead into the
                # assassination/spy-shot phase. update-current-games-list is
                # broadcast when mission state changes, so this is the closest
                # public socket timestamp available to a spectator bot.
                mission_history = game.get("missionHistory") or []
                succeeded = sum(
                    1
                    for result in mission_history
                    if str(result).casefold() == "succeeded"
                )
                if succeeded >= 3:
                    self._assassination_started_at.setdefault(room_id, now)

            elif status == "finished":
                self._game_finished_at.setdefault(room_id, now)

        # Timing for vanished rooms is no longer useful unless the room is
        # currently being finalized.
        known = (
            set(self._tracked)
            | self._finalizing
            | live_room_ids
        )
        for mapping in (
            self._game_started_at,
            self._game_finished_at,
            self._assassination_started_at,
        ):
            for room_id in list(mapping):
                if room_id not in known:
                    mapping.pop(room_id, None)

    @staticmethod
    def _format_duration(seconds: float | None) -> str | None:
        if seconds is None or seconds < 0:
            return None
        total = int(round(seconds))
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours}h {minutes}m {secs}s"
        if minutes:
            return f"{minutes}m {secs}s"
        return f"{secs}s"

    async def _listen_once(self) -> None:
        source = self.scraper.get_authenticated_session()
        jar = aiohttp.CookieJar()
        for cookie in source.cookie_jar:
            jar.update_cookies({cookie.key: cookie.value})
        timeout = aiohttp.ClientTimeout(total=None, connect=20, sock_connect=20, sock_read=None)
        async with aiohttp.ClientSession(timeout=timeout, cookie_jar=jar, headers={"User-Agent":"Mozilla/5.0 ProAvalon-Community-Stats-Bot","Origin":"https://proavalon.com"}) as session:
            async with session.ws_connect(
                self.SOCKET_URL,
                heartbeat=None,
                autoping=True,
                receive_timeout=75,
            ) as ws:
                self._websocket = ws
                rotator = None
                connected = False
                try:
                    async for message in ws:
                        if message.type != aiohttp.WSMsgType.TEXT:
                            if message.type in {aiohttp.WSMsgType.CLOSED,aiohttp.WSMsgType.CLOSE,aiohttp.WSMsgType.ERROR}:
                                break
                            continue
                        data = message.data
                        if data.startswith("0"):
                            await ws.send_str("40"); continue
                        if data == "2":
                            await ws.send_str("3"); continue
                        if data.startswith("40"):
                            if not connected:
                                connected = True
                                self.connected = True
                                self._reconnect_delay = 0
                                # A previous socket may have disconnected after
                                # join-room but before final game-data arrived.
                                # Every unfinished tracked room must be eligible
                                # for another final inspection on this socket.
                                self._final_visit_started.difference_update(
                                    room_id
                                    for room_id in self._tracked
                                    if room_id not in self._finalizing
                                )
                                print("ProAvalon live rating/match socket connected.")
                                if self.bot is not None:
                                    cog = self.bot.get_cog("LeaderboardCommands")
                                    notify = getattr(
                                        cog, "notify_proavalon_connected", None
                                    )
                                    if notify is not None:
                                        notify()
                                rotator = asyncio.create_task(self._room_rotator())
                            continue
                        if not data.startswith("42"):
                            continue
                        try:
                            payload = json.loads(data[2:])
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(payload, list) or len(payload) < 2:
                            continue
                        event, event_data = payload[0], payload[1]
                        if event == "update-current-players-list" and isinstance(event_data, list):
                            count = await upsert_online_ratings(event_data)
                            if count:
                                print(f"Updated last-known ratings for {count} online players.")
                                await self._reconcile_offline_postgame_ratings(
                                    event_data
                                )
                        elif event == "update-current-games-list" and isinstance(event_data, list):
                            self._observe_game_timing(event_data)
                            self._games = {int(g["roomId"]): g for g in event_data if isinstance(g, dict) and g.get("roomId") is not None}
                        elif event == "update-room-players" and isinstance(event_data, list) and self._current_room is not None:
                            names = [p.get("username") for p in event_data if isinstance(p, dict) and isinstance(p.get("username"), str)]
                            if names:
                                self._room_rosters[self._current_room] = names
                                if self._current_room == self._pregame_probe_room:
                                    self._pregame_rosters[self._current_room] = list(names)
                                else:
                                    await self._consider_roster(self._current_room, names)
                                roster_waiter = self._roster_waiters.get(self._current_room)
                                if roster_waiter is not None and not roster_waiter.done():
                                    roster_waiter.set_result(list(names))
                        elif event == "game-data" and isinstance(event_data, dict):
                            await self._handle_game_data(event_data)
                finally:
                    if rotator:
                        rotator.cancel()
                    self._websocket = None
                    self.connected = False
                    self._current_room = None
        raise ConnectionError("ProAvalon closed the live socket.")

    async def _reconcile_offline_postgame_ratings(
        self,
        online_players: list[dict],
    ) -> None:
        """Repair archived N/A changes when an offline player reappears."""
        observed: dict[str, tuple[int, str | None]] = {}
        for player in online_players:
            if not isinstance(player, dict):
                continue
            username = player.get("displayUsername")
            if not isinstance(username, str) or not username.strip():
                continue
            snapshot = get_cached_rating(username)
            if snapshot is None:
                continue
            observed[username.casefold()] = (
                snapshot.rating,
                snapshot.rating_bracket,
            )

        reconciled = await reconcile_pending_rating_changes(observed)
        for match in reconciled:
            updates = {
                str(item["username"]).casefold(): item
                for item in match["updates"]
            }
            channel_id = match.get("channel_id")
            message_id = match.get("message_id")
            if self.bot is not None and channel_id and message_id:
                try:
                    channel = self.bot.get_channel(int(channel_id))
                    if channel is None:
                        channel = await self.bot.fetch_channel(int(channel_id))
                    message = await channel.fetch_message(int(message_id))
                    if message.embeds:
                        embed = message.embeds[0].copy()
                        for index, field in enumerate(embed.fields):
                            if field.name not in {
                                "Resistance", "Spies", "Other Players"
                            }:
                                continue
                            revised_lines: list[str] = []
                            changed = False
                            for line in str(field.value).splitlines():
                                revised = line
                                for key, update in updates.items():
                                    if line.casefold().startswith(f"`{key}` —"):
                                        parts = line.split(" — ", 2)
                                        if len(parts) == 3:
                                            revised = (
                                                f"{parts[0]} — {parts[1]} — "
                                                f"{update['before']:,} → "
                                                f"{update['after']:,} "
                                                f"({update['change']:+d})"
                                            )
                                            changed = True
                                        break
                                revised_lines.append(revised)
                            if changed:
                                embed.set_field_at(
                                    index,
                                    name=field.name,
                                    value="\n".join(revised_lines)[:1024],
                                    inline=field.inline,
                                )

                        # Editing an embed that references an existing
                        # attachment can make Discord render the original
                        # voting chart once as a loose attachment and again
                        # inside the embed. Replace that attachment exactly as
                        # the YouTube-link reconciliation path does.
                        archived_match = await get_match_for_recording(
                            int(match["guild_id"]),
                            int(match["room_id"]),
                        )

                        def archived_json(column: str, fallback):
                            if archived_match is None:
                                return fallback
                            raw = archived_match[column]
                            if raw is None:
                                return fallback
                            try:
                                return json.loads(str(raw))
                            except (
                                TypeError,
                                ValueError,
                                json.JSONDecodeError,
                            ):
                                return fallback

                        chart = build_vote_history_png({
                            "voteHistory": archived_json(
                                "vote_history_json", None
                            ),
                            "playerUsernamesOrdered": archived_json(
                                "players_json", []
                            ),
                            "missionHistory": archived_json(
                                "mission_history_json", []
                            ),
                            "numFailsHistory": archived_json(
                                "fails_history_json", []
                            ),
                            "see": {
                                "roles": archived_json("roles_json", [])
                            },
                        })
                        retained_attachments = [
                            attachment
                            for attachment in message.attachments
                            if not attachment.filename.startswith(
                                "voting-history"
                            )
                        ]
                        if chart:
                            chart_filename = (
                                f"voting-history-room-{match['room_id']}"
                                "-ratings.png"
                            )
                            chart_file = discord.File(
                                BytesIO(chart), filename=chart_filename
                            )
                            embed.set_image(
                                url=f"attachment://{chart_filename}"
                            )
                            edited = await message.edit(
                                embed=embed,
                                attachments=[
                                    *retained_attachments,
                                    chart_file,
                                ],
                            )
                            edited_image_url = (
                                getattr(edited.embeds[0].image, "url", None)
                                if edited.embeds
                                else None
                            )
                            if not edited_image_url:
                                raise RuntimeError(
                                    "Discord accepted the MMR edit but did "
                                    "not retain the regenerated voting chart."
                                )
                        else:
                            embed.set_image(url=None)
                            await message.edit(
                                embed=embed,
                                attachments=retained_attachments,
                            )
                    await append_recording_audit(
                        int(match["guild_id"]),
                        int(match["room_id"]),
                        "offline_ratings_reconciled",
                        detail=", ".join(
                            f"{item['username']} {item['change']:+d}"
                            for item in match["updates"]
                        ),
                    )
                except Exception as error:
                    print(
                        "Offline ratings were saved, but the match-history "
                        f"message could not be updated: {error}"
                    )
            print(
                f"Reconciled {len(match['updates'])} offline postgame "
                f"rating(s) for room {match['room_id']}."
            )
            live_leaderboard = self.bot.get_cog(
                "DailyLeaderboardCommands"
            ) if self.bot is not None else None
            schedule_live_refresh = getattr(
                live_leaderboard, "schedule_live_refresh", None
            )
            if schedule_live_refresh is not None:
                schedule_live_refresh(int(match["guild_id"]))

    def get_recorder_lobby_snapshot(self) -> list[dict]:
        """Return the public lobby state needed by an external recorder."""
        snapshot = []
        for room_id, game in self._games.items():
            tracked = self._tracked.get(room_id) or {}
            live_data = tracked.get("last_data") or {}
            snapshot.append({
                "room_id": int(room_id),
                "status": str(game.get("status") or ""),
                "phase": str(live_data.get("phase") or ""),
                "player_count": game.get("numOfPlayersInside"),
                "max_players": game.get("maxNumPlayers"),
                "password_locked": bool(game.get("passwordLocked", False)),
                "players": list(
                    self._pregame_rosters.get(room_id)
                    or self._room_rosters.get(room_id)
                    or []
                ),
            })
        return snapshot

    async def get_fresh_recorder_lobby_snapshot(self) -> list[dict]:
        """Refresh public waiting-room rosters for an on-demand command."""
        if self._websocket is None:
            return self.get_recorder_lobby_snapshot()

        loop = asyncio.get_running_loop()
        waiting_rooms: list[int] = []
        for room_id, game in self._games.items():
            status = str(game.get("status") or "").casefold()
            try:
                player_count = int(game.get("numOfPlayersInside", 0))
            except (TypeError, ValueError):
                player_count = 0
            if (
                status not in {"game in progress", "finished"}
                and player_count > 0
                and not game.get("passwordLocked", False)
            ):
                waiting_rooms.append(int(room_id))

        for room_id in sorted(waiting_rooms):
            async with self._room_action_lock:
                future = loop.create_future()
                self._roster_waiters[room_id] = future
                self._current_room = room_id
                try:
                    await self._emit("join-room", room_id)
                    try:
                        roster = await asyncio.wait_for(future, timeout=2.5)
                        self._room_rosters[room_id] = list(roster)
                    except asyncio.TimeoutError:
                        pass
                finally:
                    await self._emit("leave-room", "")
                    self._roster_waiters.pop(room_id, None)
                    self._current_room = None

        return self.get_recorder_lobby_snapshot()

    async def _consider_roster(self, room_id, names):
        if len(names) != 10:
            return
        seasons = await get_all_active_seasons()
        matched = []
        for season in seasons:
            if season_uses_linked_accounts(season):
                linked_rows = await get_active_season_linked_users(
                    int(season["guild_id"]),
                    int(season["season_number"]),
                )
                eligible = {
                    str(row["proavalon_username"]).casefold()
                    for row in linked_rows
                }
                qualifies = all(name.casefold() in eligible for name in names)
            else:
                prefix = str(season["required_prefix"]).casefold()
                qualifies = all(
                    name.casefold().startswith(prefix) for name in names
                )
            if qualifies:
                matched.append(season)
        if not matched:
            return
        detected_now = datetime.now(timezone.utc)
        is_new_tracking = room_id not in self._tracked
        observed_start = self._game_started_at.get(room_id, detected_now)
        state = self._tracked.setdefault(
            room_id,
            {
                "detected_at": detected_now.isoformat(),
                "game_started_at": observed_start.isoformat(),
                "seasons": {},
                "pre": {},
                "last_data": None,
            },
        )
        for name in names:
            snap = get_cached_rating(name)
            if snap is not None and name.casefold() not in state["pre"]:
                state["pre"][name.casefold()] = {"rating": snap.rating, "bracket": snap.rating_bracket}
        for season in matched:
            sid = int(season["id"])
            state["seasons"][sid] = dict(season)
            if is_new_tracking:
                await append_recording_audit(
                    int(season["guild_id"]),
                    room_id,
                    "match_tracking_started",
                    detail=state["game_started_at"],
                )
            for name in names:
                await register_season_player(sid, name)  # void list is respected here
        print(f"Tracking qualifying season match in ProAvalon room {room_id}: {', '.join(names)}")

    async def _handle_game_data(self, data):
        room_id = data.get("roomId")
        if room_id is None:
            return
        try: room_id = int(room_id)
        except (TypeError, ValueError): return
        names = self._room_rosters.get(room_id)
        if not names:
            raw = data.get("playerUsernamesOrdered") or []
            if len(raw) == 10 and all(isinstance(x, str) for x in raw):
                names = raw
                await self._consider_roster(room_id, names)
        state = self._tracked.get(room_id)
        if state is None:
            return
        state["last_data"] = data

        waiter = self._snapshot_waiters.get(room_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(data)

        if str(data.get("phase", "")).casefold() == "finished" and room_id not in self._finalizing:
            self._finalizing.add(room_id)
            asyncio.create_task(self._finalize_room_guarded(room_id))

    async def _finalize_room_guarded(self, room_id: int) -> None:
        attempt = 0
        while room_id in self._tracked:
            if attempt:
                self._finalizing.add(room_id)
            try:
                await self._finalize_room(room_id)
                return
            except Exception as error:
                attempt += 1
                delay = min(300, 2 ** min(attempt, 8))
                print(
                    f"Could not finalize season match for room {room_id}: "
                    f"{error!r}. Retrying in {delay} seconds."
                )
                state = self._tracked.get(room_id) or {}
                for season in (state.get("seasons") or {}).values():
                    try:
                        await append_recording_audit(
                            int(season["guild_id"]),
                            room_id,
                            "match_finalization_failed",
                            detail=repr(error),
                        )
                    except Exception as audit_error:
                        print(
                            f"Could not persist match finalization failure for "
                            f"room {room_id}: {audit_error!r}"
                        )
                await asyncio.sleep(delay)

    async def _finalize_room(self, room_id):
        try:
            # finishGame broadcasts refreshed ratings immediately afterward.
            await asyncio.sleep(2.5)
            state = self._tracked.get(room_id)
            if not state or not state.get("last_data"):
                return
            data = state["last_data"]
            real_players = self._room_rosters.get(room_id) or data.get("playerUsernamesOrdered") or []
            roles = ((data.get("see") or {}).get("roles") or [])

            # Give the ordinary online-player broadcast a few more seconds to
            # publish postgame ratings. Anyone who leaves before that update
            # is then refreshed directly from their profile instead of being
            # incorrectly shown as a 0-point change.
            for _ in range(5):
                stale = [
                    name for name in real_players
                    if state["pre"].get(name.casefold()) is not None
                    and (
                        get_cached_rating(name) is None
                        or get_cached_rating(name).rating
                        == state["pre"][name.casefold()]["rating"]
                    )
                ]
                if not stale:
                    break
                await asyncio.sleep(1)

            # ProAvalon's profile API can trail the game result by several
            # seconds. Retry unresolved players instead of converting an old
            # pregame value into +0 or giving up as N/A after one lookup.
            # Keep the initial match-history post reasonably fast. If the
            # website still has not published an offline player's new rating,
            # the persistent reconciliation path below repairs the archived
            # row and Discord message when that player next appears online.
            refresh_delays = (0, 5, 10, 15)
            for attempt, retry_delay in enumerate(refresh_delays, start=1):
                stale = [
                    name for name in real_players
                    if state["pre"].get(name.casefold()) is not None
                    and (
                        get_cached_rating(name) is None
                        or get_cached_rating(name).rating
                        == state["pre"][name.casefold()]["rating"]
                    )
                ]
                if not stale:
                    break
                if retry_delay:
                    await asyncio.sleep(retry_delay)
                for name in stale:
                    before_rating = state["pre"][name.casefold()]["rating"]
                    try:
                        canonical, rating, bracket = await asyncio.wait_for(
                            self.scraper.get_current_rating(name),
                            timeout=30,
                        )
                        if rating is not None and rating != before_rating:
                            await upsert_observed_rating(
                                canonical,
                                rating,
                                bracket,
                            )
                    except Exception as error:
                        print(
                            f"Could not refresh offline postgame rating for "
                            f"{name} (attempt {attempt}/{len(refresh_delays)}): "
                            f"{type(error).__name__}: {error}"
                        )

            changes = []
            for idx, name in enumerate(real_players):
                before = state["pre"].get(name.casefold())
                after = get_cached_rating(name)
                if (
                    before is not None
                    and after is not None
                    and after.rating == before["rating"]
                ):
                    after = None
                changes.append({
                    "username": name,
                    "role": roles[idx] if idx < len(roles) else None,
                    "before": before["rating"] if before else None,
                    "after": after.rating if after else None,
                    "change": (after.rating-before["rating"]) if before and after else None,
                    "old_bracket": before["bracket"] if before else None,
                    "new_bracket": after.rating_bracket if after else None,
                })
            # Use the first public lobby timestamps we observed for start/end.
            # This is normally within one game-list update of ProAvalon's own
            # server timestamps.
            finished_at = self._game_finished_at.get(
                room_id,
                datetime.now(timezone.utc),
            )
            start_candidates: list[datetime] = []
            for value in (
                self._game_started_at.get(room_id),
                state.get("game_started_at"),
            ):
                try:
                    parsed = (
                        value
                        if isinstance(value, datetime)
                        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                    )
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    start_candidates.append(parsed.astimezone(timezone.utc))
                except (TypeError, ValueError):
                    pass

            # Recover the original start after a process/socket reconnect from
            # Pbot's persisted observation or Craig's recording-start audit.
            persisted_starts = await get_room_recording_start_times(
                [int(season["guild_id"]) for season in state["seasons"].values()],
                room_id,
                since=(finished_at - timedelta(hours=8)).isoformat(),
            )
            for value in persisted_starts:
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    parsed = parsed.astimezone(timezone.utc)
                    if parsed <= finished_at:
                        start_candidates.append(parsed)
                except (TypeError, ValueError):
                    pass
            started_at = min(start_candidates) if start_candidates else None
            game_duration_seconds = (
                (finished_at - started_at).total_seconds()
                if started_at is not None
                else None
            )

            assassination_started_at = self._assassination_started_at.get(room_id)
            shot_duration_seconds = (
                (finished_at - assassination_started_at).total_seconds()
                if assassination_started_at is not None
                else None
            )

            canonical = json.dumps({"room":room_id,"players":[x.casefold() for x in real_players],"winner":data.get("winner"),"missions":data.get("missionHistory"),"votes":data.get("voteHistory")}, sort_keys=True, separators=(",",":"))
            fingerprint = hashlib.sha256(canonical.encode()).hexdigest()
            public_cards = ((data.get("publicData") or {}).get("cards") or {})
            public_roles = ((data.get("publicData") or {}).get("roles") or {})
            assassin_shots = []
            if isinstance(public_roles, dict):
                assassin_shots = [
                    name
                    for name in (
                        public_roles.get("assassinShotUsername"),
                        public_roles.get("assassinShotUsername2"),
                    )
                    if isinstance(name, str) and name.strip()
                ]
            roles_by_name = {
                str(name).casefold(): (
                    str(roles[index]) if index < len(roles) else ""
                )
                for index, name in enumerate(real_players)
            }
            votes = data.get("voteHistory") or {}
            m1_hammer_username = m1_hammer_from_vote_history(
                list(real_players), votes
            )
            hammer_role = roles_by_name.get(
                str(m1_hammer_username or "").casefold(), ""
            ).replace(" ", "").casefold()
            if hammer_role in {
                "resistance", "tristan", "isolde", "percival", "merlin",
                "melron", "moregano",
            }:
                m1_hammer_alignment = "Resistance"
            elif hammer_role in {
                "spy", "assassin", "morgana", "mordred", "oberon",
                "hitberon", "mordredassassin",
            }:
                m1_hammer_alignment = "Spy"
            else:
                m1_hammer_alignment = None
            card_history = {}
            if isinstance(public_cards, dict):
                for card_key, card_data in public_cards.items():
                    if isinstance(card_data, dict):
                        history = card_data.get("history") or []
                        if isinstance(history, list):
                            card_history[str(card_data.get("name") or card_key)] = [
                                str(value) for value in history
                                if isinstance(value, str) and value.strip()
                            ]
            for sid, season in state["seasons"].items():
                match_id = await save_match(
                    season_id=sid,
                    fingerprint=fingerprint,
                    room_id=room_id,
                    detected_at=state["detected_at"],
                    winner=data.get("winner"),
                    game_mode=(self._games.get(room_id) or {}).get("gameMode"),
                    mission_history=data.get("missionHistory") or [],
                    fails_history=data.get("numFailsHistory") or [],
                    vote_history=data.get("voteHistory"),
                    players=real_players,
                    roles=roles,
                    assassin_shots=assassin_shots,
                    m1_hammer_username=m1_hammer_username,
                    m1_hammer_alignment=m1_hammer_alignment,
                    rating_changes=changes,
                    card_history=card_history,
                    game_duration_seconds=game_duration_seconds,
                    assassination_duration_seconds=shot_duration_seconds,
                )
                if match_id is not None:
                    # Match history is the critical operation. Post it before
                    # any optional role reconciliation so slow profile lookups
                    # or a Discord role rate limit cannot hold the result (and
                    # every later room) hostage.
                    await self._post_match(
                        season,
                        fingerprint,
                        data,
                        changes,
                        None,
                        game_duration_seconds=game_duration_seconds,
                        shot_duration_seconds=shot_duration_seconds,
                        match_id=match_id,
                    )
                    live_leaderboard = self.bot.get_cog(
                        "DailyLeaderboardCommands"
                    ) if self.bot is not None else None
                    schedule_live_refresh = getattr(
                        live_leaderboard, "schedule_live_refresh", None
                    )
                    if schedule_live_refresh is not None:
                        schedule_live_refresh(int(season["guild_id"]))
                    # Refresh roles only after the match is safely posted. The
                    # 15-minute task remains a backup if this attempt is paused
                    # by the role-sync circuit breaker.
                    await self._sync_roles_after_match(season, real_players)
            self._tracked.pop(room_id, None)
            self._room_rosters.pop(room_id, None)
            self._game_started_at.pop(room_id, None)
            self._game_finished_at.pop(room_id, None)
            self._assassination_started_at.pop(room_id, None)
        finally:
            self._finalizing.discard(room_id)

    async def get_current_match_snapshots(self, guild_id: int) -> list[dict]:
        """Return fresh public snapshots for qualifying live matches in a guild.

        The tracker already knows which live rooms belong to each active
        community season. This method briefly re-enters each live room only
        when /current-match is requested, so normal operation still avoids
        repeated join/leave spam.
        """
        candidate_rooms: list[int] = []
        for room_id, state in list(self._tracked.items()):
            game = self._games.get(room_id) or {}
            if str(game.get("status") or "").casefold() != "game in progress":
                continue

            belongs_to_guild = any(
                int(season.get("guild_id")) == int(guild_id)
                for season in (state.get("seasons") or {}).values()
                if season.get("guild_id") is not None
            )
            if belongs_to_guild:
                candidate_rooms.append(int(room_id))

        snapshots: list[dict] = []
        loop = asyncio.get_running_loop()

        for room_id in sorted(candidate_rooms):
            state = self._tracked.get(room_id) or {}
            game = dict(self._games.get(room_id) or {})
            data = state.get("last_data") or {}

            # Ask ProAvalon for a fresh public game-data payload on demand.
            if self._websocket is not None:
                async with self._room_action_lock:
                    future = loop.create_future()
                    self._snapshot_waiters[room_id] = future
                    self._current_room = room_id
                    try:
                        await self._emit("join-room", room_id)
                        try:
                            data = await asyncio.wait_for(future, timeout=2.5)
                        except asyncio.TimeoutError:
                            data = state.get("last_data") or data or {}
                    finally:
                        await self._emit("leave-room", "")
                        self._current_room = None
                        self._snapshot_waiters.pop(room_id, None)

            players = (
                self._room_rosters.get(room_id)
                or data.get("playerUsernamesOrdered")
                or []
            )

            snapshots.append({
                "room_id": room_id,
                "game": game,
                "data": data,
                "players": list(players),
                "started_at": self._game_started_at.get(room_id),
            })

        return snapshots

    async def _sync_roles_after_match(self, season, players):
        """Immediately reconcile Discord roles after one archived match."""
        if self.bot is None:
            return None

        guild = self.bot.get_guild(int(season["guild_id"]))
        if guild is None:
            return None

        role_cog = self.bot.get_cog("DiscordRoleCommands")
        if role_cog is None or not hasattr(role_cog, "sync_guild"):
            print(
                f"Could not immediately sync roles for guild {guild.id}: "
                "DiscordRoleCommands cog is unavailable."
            )
            return None

        # Match participants are the only profiles whose game totals/WR just
        # changed, so evict them before the role sync requests fresh profiles.
        for username in players:
            if isinstance(username, str):
                self.bot.profile_cache.remove(username)

        try:
            result = await role_cog.sync_guild(guild)
            print(
                f"Immediate role sync after match for guild {guild.id}: "
                f"+{result.added} / -{result.removed}"
            )
            if result.errors:
                print(
                    f"Immediate role sync warnings for guild {guild.id}: "
                    + " | ".join(result.errors)
                )
            return result
        except Exception as error:
            # Never let a Discord-role error prevent match archival/history.
            print(
                f"Immediate role sync failed for guild {guild.id}: "
                f"{type(error).__name__}: {error}"
            )
            return None

    async def _player_display_map(self, season) -> dict[str, str]:
        """Map linked ProAvalon usernames to Discord mentions for this season."""
        try:
            rows = await get_active_season_linked_users(
                int(season["guild_id"]),
                int(season["season_number"]),
            )
        except Exception:
            return {}

        return {
            str(row["proavalon_username"]).casefold():
                f"<@{int(row['discord_user_id'])}>"
            for row in rows
            if row["discord_user_id"] is not None
        }

    async def _post_match(
        self,
        season,
        fingerprint,
        data,
        changes,
        role_sync_result=None,
        *,
        game_duration_seconds: float | None = None,
        shot_duration_seconds: float | None = None,
        match_id: int | None = None,
    ):
        if self.bot is None:
            return
        configs = await get_enabled_match_configs()
        config = next((c for c in configs if str(c["guild_id"]) == str(season["guild_id"])), None)
        if config is None:
            await append_recording_audit(
                int(season["guild_id"]),
                int(data.get("roomId")),
                "match_history_not_configured",
            )
            return
        channel = self.bot.get_channel(int(config["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(config["channel_id"]))
            except discord.DiscordException as error:
                await append_recording_audit(
                    int(season["guild_id"]),
                    int(data.get("roomId")),
                    "match_history_channel_failed",
                    detail=str(error),
                )
                print(f"Could not fetch season match channel: {error}")
                raise
        winner = str(data.get("winner") or "Unknown")
        winner_key = winner.strip().casefold()
        if winner_key in {"resistance", "res"}:
            embed_color = discord.Color.green()
        elif winner_key in {"spy", "spies"}:
            embed_color = discord.Color.red()
        else:
            embed_color = discord.Color.blurple()

        embed = discord.Embed(
            title=(
                f"{season_display_name(season)} — "
                f"Match #{match_id} Result"
                if match_id is not None
                else f"{season_display_name(season)} — Match Result"
            ),
            description=f"**{winner} Victory**",
            color=embed_color,
        )
        missions = data.get("missionHistory") or []
        if missions:
            icons = ["✅" if str(x).casefold()=="succeeded" else "❌" if str(x).casefold()=="failed" else "➖" for x in missions]
            embed.add_field(name="Missions", value=" ".join(icons), inline=False)
        game_time = self._format_duration(game_duration_seconds)
        if game_time:
            embed.add_field(
                name="Game Time",
                value=f"**{game_time}**",
                inline=False,
            )
        player_update_lines: list[str] = []
        display_map = await self._player_display_map(season)

        # Use the previous archived match as the canonical "before" rank for
        # announcements. The live lobby feed can occasionally lag by one game,
        # which used to make the same promotion/demotion appear repeatedly.
        previous_brackets = await get_previous_player_brackets(
            int(season["id"]),
            fingerprint,
            [
                str(item.get("username", ""))
                for item in changes
                if isinstance(item, dict)
            ],
        )

        rank_order = {
            "unranked": 0,
            "iron": 1,
            "bronze": 2,
            "silver": 3,
            "gold": 4,
            "platinum": 5,
            "diamond": 6,
            "champion": 7,
        }

        role_order = {
            # Resistance: 2 VTs, lovers, Percival, Merlin.
            "resistance": 0,
            "tristan": 1,
            "isolde": 2,
            "percival": 3,
            "merlin": 4,
            # Standard four spies.
            "assassin": 10,
            "morgana": 11,
            "mordred": 12,
            "oberon": 13,
        }
        resistance_roles = {
            "resistance", "tristan", "isolde", "percival", "merlin",
            "melron", "moregano",
        }
        spy_roles = {
            "spy", "assassin", "morgana", "mordred", "oberon",
            "hitberon", "mordredassassin",
        }

        resistance_players = []
        spy_players = []
        other_players = []

        for original_index, item in enumerate(changes):
            role = item.get("role") or "Unknown"
            role_key = str(role).casefold()
            b = item.get("before")
            a = item.get("after")
            d = item.get("change")
            if b is None:
                rating_text = "Rating unavailable"
            elif a is None:
                rating_text = f"{b:,} → Pending"
            else:
                rating_text = f"{b:,} → {a:,} ({d:+d})"
            line = (
                f"`{item['username']}` — **{role}** — {rating_text}"
            )
            sort_key = (role_order.get(role_key, 99), original_index)

            if role_key in resistance_roles:
                resistance_players.append((sort_key, line))
            elif role_key in spy_roles:
                spy_players.append((sort_key, line))
            else:
                other_players.append((sort_key, line))

            username_key = str(item["username"]).casefold()
            recorded_old = previous_brackets.get(username_key)
            old = recorded_old or item.get("old_bracket")
            new = item.get("new_bracket")
            if old and new and str(old).casefold() != str(new).casefold():
                old_key = str(old).casefold()
                new_key = str(new).casefold()
                display = display_map.get(
                    str(item["username"]).casefold(),
                    f"`{item['username']}`",
                )
                old_value = rank_order.get(old_key)
                new_value = rank_order.get(new_key)
                if old_value is not None and new_value is not None:
                    if old_key == "unranked" and new_key != "unranked":
                        player_update_lines.append(
                            f"{display} has earned their first rank: "
                            f"**{str(new).title()}**!"
                        )
                    else:
                        direction = (
                            "promoted" if new_value > old_value else "demoted"
                        )
                        player_update_lines.append(
                            f"{display} has been **{direction}** to "
                            f"**{str(new).title()}**!"
                        )
                else:
                    player_update_lines.append(
                        f"{display} is now **{str(new).title()}**!"
                    )

        resistance_players.sort(key=lambda entry: entry[0])
        spy_players.sort(key=lambda entry: entry[0])
        other_players.sort(key=lambda entry: entry[0])

        if resistance_players:
            embed.add_field(
                name="Resistance",
                value="\n".join(line for _, line in resistance_players)[:1024],
                inline=False,
            )
        if spy_players:
            embed.add_field(
                name="Spies",
                value="\n".join(line for _, line in spy_players)[:1024],
                inline=False,
            )
        if other_players:
            embed.add_field(
                name="Other Players",
                value="\n".join(line for _, line in other_players)[:1024],
                inline=False,
            )

        # Ref of the Rain card history is already exposed by ProAvalon's
        # public role/card game-data, just like the website's card-history UI.
        public_data = data.get("publicData") or {}
        public_cards = public_data.get("cards") or {}
        ref_history: list[str] = []
        if isinstance(public_cards, dict):
            for card_key, card_data in public_cards.items():
                if not isinstance(card_data, dict):
                    continue
                card_name = str(card_data.get("name") or card_key or "")
                normalized = card_name.replace("_", " ").replace("-", " ").casefold()
                if "ref" in normalized and "rain" in normalized:
                    history = card_data.get("history") or []
                    ref_history = [
                        str(username)
                        for username in history
                        if isinstance(username, str) and username.strip()
                    ]
                    if ref_history:
                        break

        if ref_history:
            embed.add_field(
                name="Ref of the Rain",
                value=" → ".join(f"`{username}`" for username in ref_history),
                inline=False,
            )

        # If Spies win by putting the third failed mission on the board,
        # call out the Resistance players who approved that final dirty crit
        # proposal. These same votes are included in their Crit Errors.
        wrong_on_crit = final_third_fail_wrong_voters_from_live_data(data)
        if wrong_on_crit:
            embed.add_field(
                name="Wrong on Crit",
                value=(
                    ", ".join(f"`{name}`" for name in wrong_on_crit)
                    + " approved the dirty mission that gave Spies their third fail."
                )[:1024],
                inline=False,
            )

        # The Assassin public-data payload contains the assassination target.
        # It is available to spectators in the final cumulative game-data.
        public_roles = (public_data.get("roles") or {})
        shot_names = [
            public_roles.get("assassinShotUsername"),
            public_roles.get("assassinShotUsername2"),
        ]
        shot_names = [
            name for name in shot_names
            if isinstance(name, str) and name.strip()
        ]
        if shot_names:
            roles_by_name = {
                str(item.get("username", "")).casefold():
                    (item.get("role") or "Unknown")
                for item in changes
            }
            shot_lines = []
            for name in shot_names:
                shot_role = roles_by_name.get(name.casefold(), "Unknown")
                shot_lines.append(f"`{name}` — **{shot_role}**")
            shot_time = self._format_duration(shot_duration_seconds)
            if shot_time:
                shot_lines.append(f"**Shot time:** {shot_time}")
            embed.add_field(
                name="Shot",
                value="\n".join(shot_lines),
                inline=False,
            )

        # Special award role ownership changes are produced by the same role
        # reconciliation that just updated Discord, so the history and actual
        # server roles stay in lock-step.
        award_update_lines: list[str] = []
        if role_sync_result is not None:
            for transition in role_sync_result.award_transitions:
                role_id = int(transition["role_id"])
                previous_ids = {int(x) for x in transition["previous_user_ids"]}
                new_ids = {int(x) for x in transition["new_user_ids"]}
                if previous_ids == new_ids:
                    continue

                role_mention = f"<@&{role_id}>"
                gained = sorted(new_ids - previous_ids)
                lost = sorted(previous_ids - new_ids)
                retained = sorted(new_ids & previous_ids)

                def mentions(ids: list[int]) -> str:
                    return ", ".join(f"<@{user_id}>" for user_id in ids)

                if new_ids and not previous_ids:
                    holders = mentions(sorted(new_ids))
                    verb = "is" if len(new_ids) == 1 else "are"
                    award_update_lines.append(
                        f"{holders} {verb} now {role_mention}!"
                    )
                elif gained and lost:
                    holders = mentions(sorted(new_ids))
                    verb = "is" if len(new_ids) == 1 else "are"
                    previous = mentions(lost)
                    owner_label = (
                        "Previous owner" if len(lost) == 1
                        else "Previous owners"
                    )
                    award_update_lines.append(
                        f"{holders} {verb} now {role_mention}! "
                        f"**{owner_label}:** {previous}"
                    )
                elif gained:
                    newcomers = mentions(gained)
                    if retained:
                        award_update_lines.append(
                            f"{newcomers} has joined {mentions(retained)} "
                            f"as {role_mention}!"
                        )
                    else:
                        award_update_lines.append(
                            f"{newcomers} is now {role_mention}!"
                        )
                elif lost and new_ids:
                    holders = mentions(sorted(new_ids))
                    award_update_lines.append(
                        f"{holders} now holds {role_mention}. "
                        f"**Previous co-holder(s):** {mentions(lost)}"
                    )
                elif lost and not new_ids:
                    award_update_lines.append(
                        f"{role_mention} is now vacant. "
                        f"**Previous owner(s):** {mentions(lost)}"
                    )

        if player_update_lines or award_update_lines:
            combined_updates = list(player_update_lines)
            if player_update_lines and award_update_lines:
                combined_updates.append("──────────")
            combined_updates.extend(award_update_lines)
            embed.add_field(
                name="Player Updates",
                value="\n".join(combined_updates)[:1024],
                inline=False,
            )
        if data.get("voteHistory") is None:
            embed.add_field(name="Voting History", value="Vote history was disabled for this match.", inline=False)
        youtube = await get_recording_integration(int(season["guild_id"]), "youtube")
        if youtube and youtube["enabled"] and match_id is not None:
            # The upload may have completed before this Discord message was
            # ready. Read the archived row again at the last possible moment
            # so a finished upload is linked on the initial send, rather than
            # briefly showing a stale processing message.
            archived_match = await get_match_for_recording(
                int(season["guild_id"]), int(data.get("roomId"))
            )
            youtube_url = (
                str(archived_match["youtube_url"])
                if archived_match is not None and archived_match["youtube_url"]
                else None
            )
            embed.add_field(
                name="Recording",
                value=(
                    f"[Watch the full match on YouTube]({youtube_url})"
                    if youtube_url
                    else "Processing and uploading to YouTube…"
                ),
                inline=False,
            )
            if not youtube_url:
                await set_recording_status_by_season_match(
                    int(season["id"]), match_id, "processing"
                )
        embed.set_footer(text=f"Room {data.get('roomId')} • Automatically archived")
        chart = build_vote_history_png(data)
        try:
            if chart:
                file=discord.File(BytesIO(chart), filename="voting-history.png")
                embed.set_image(url="attachment://voting-history.png")
                message = await channel.send(embed=embed,file=file)
            else:
                message = await channel.send(embed=embed)
            await mark_match_posted(
                int(season["id"]), fingerprint, channel.id, message.id
            )
            await append_recording_audit(
                int(season["guild_id"]),
                int(data.get("roomId")),
                "match_history_posted",
                detail=f"Discord message {message.id}.",
            )
        except Exception as error:
            print(f"Could not post season match: {error}")
            await append_recording_audit(
                int(season["guild_id"]),
                int(data.get("roomId")),
                "match_history_post_failed",
                detail=repr(error),
            )
            raise
