from __future__ import annotations

import asyncio
import json
import os
import shutil
import ssl
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp
import certifi
from dotenv import load_dotenv


@dataclass
class ActiveRecording:
    room_id: int
    players: list[str]
    channel_id: int
    recording_id: str
    access_key: str
    delete_key: str
    started_at: float
    invalid_since: float | None = None
    postgame_deadline: float | None = None


class RecorderRequestError(RuntimeError):
    def __init__(self, status: int, detail: object | None = None) -> None:
        self.status = status
        self.detail = detail
        super().__init__(
            f"HTTP {status}" + (f": {detail}" if detail is not None else "")
        )


class Controller:
    def __init__(self) -> None:
        load_dotenv()
        self.bridge_url = os.environ["RECORDER_BRIDGE_URL"].rstrip("/")
        self.bridge_secret = os.environ["RECORDER_BRIDGE_SECRET"]
        self.guild_id = int(os.environ["DISCORD_GUILD_ID"])
        self.recorder_id = os.getenv("RECORDER_INSTANCE_ID", "recorder-1").strip()
        self.season_prefix = os.getenv("RECORDER_SEASON_PREFIX", "").strip().casefold()
        self.reported_season_prefix: str | None = None
        self.control_url = os.getenv("CRAIG_CONTROL_URL", "http://127.0.0.1:9300").rstrip("/")
        self.control_token = os.environ["CRAIG_CONTROL_TOKEN"]
        self.ferret_url = os.getenv("CRAIG_DOWNLOAD_URL", "http://127.0.0.1:9100").rstrip("/")
        self.craig_data_dir = Path(os.getenv("CRAIG_DATA_DIR", "../craig-data")).resolve()
        self.output_dir = Path(os.getenv("AUDIO_OUTPUT_DIR", "recordings")).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.active_state_path = self.output_dir / "active-craig-recording.json"
        self.video_dir = Path(os.getenv("VIDEO_OUTPUT_DIR", "../browser-recordings")).resolve()
        self.final_dir = Path(os.getenv("FINAL_OUTPUT_DIR", "final-recordings")).resolve()
        self.final_dir.mkdir(parents=True, exist_ok=True)
        self.session: aiohttp.ClientSession | None = None
        self.active: ActiveRecording | None = None
        self.processing_handoffs: set[Path] = set()
        self.background_tasks: set[asyncio.Task] = set()
        self.media_pipeline_lock = asyncio.Lock()
        self.handoff_retry_at: dict[Path, float] = {}
        self.handoff_attempts: dict[Path, int] = {}
        self.upload_max_attempts = max(
            1,
            int(os.getenv("RECORDER_UPLOAD_MAX_ATTEMPTS", "5")),
        )
        self.minimum_free_bytes = max(
            0,
            int(float(os.getenv("RECORDER_MIN_FREE_GB", "1")) * 1024**3),
        )
        self.incomplete_retention_seconds = max(
            300,
            int(
                float(os.getenv("RECORDER_INCOMPLETE_RETENTION_MINUTES", "30"))
                * 60
            ),
        )
        self.next_space_warning_at = 0.0
        self.orphan_retention_seconds = max(
            3600,
            int(os.getenv("RECORDER_ORPHAN_RETENTION_HOURS", "24")) * 3600,
        )
        self.started_game_grace_seconds = max(
            300,
            int(os.getenv("RECORDER_STARTED_GAME_GRACE_SECONDS", "7200")),
        )
        self.abandoned_replacement_overlap = max(
            1,
            min(
                10,
                int(os.getenv("RECORDER_ABANDONED_REPLACEMENT_OVERLAP", "6")),
            ),
        )
        self.max_game_seconds = max(
            300,
            int(os.getenv("RECORDER_MAX_GAME_SECONDS", "5400")),
        )
        self.craig_start_recovery_grace_seconds = max(
            30,
            int(os.getenv("RECORDER_CRAIG_START_RECOVERY_GRACE_SECONDS", "120")),
        )
        # Craig's mixed export can omit a small amount of connection/setup
        # silence even though its startedAt timestamp includes that interval.
        # Keep timestamp alignment as the source of truth, then delay the
        # exported audio by this measured compensation so speech does not lead
        # the browser recording. Positive values delay audio.
        self.audio_sync_correction_seconds = max(
            -10.0,
            min(
                10.0,
                float(os.getenv("RECORDER_AUDIO_SYNC_CORRECTION_SECONDS", "2.0")),
            ),
        )
        self.next_cleanup_at = 0.0
        self.ssl_context = ssl.create_default_context(cafile=certifi.where())

    def spawn(self, coroutine) -> asyncio.Task:
        """Keep background work strongly referenced until it finishes."""
        task = asyncio.create_task(coroutine)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    async def request(self, method: str, url: str, *, bridge=False, **kwargs):
        headers = kwargs.pop("headers", {})
        secret = self.bridge_secret if bridge else self.control_token
        headers["Authorization"] = f"Bearer {secret}"
        assert self.session is not None
        async with self.session.request(method, url, headers=headers, **kwargs) as response:
            try:
                data = await response.json(content_type=None)
            except (aiohttp.ContentTypeError, json.JSONDecodeError):
                data = {"error": await response.text()}
            if response.status >= 400:
                detail = data.get("error") or data.get("code")
                raise RecorderRequestError(response.status, detail)
            return data

    async def snapshot(self):
        return await self.request(
            "GET",
            f"{self.bridge_url}/recorder/lobbies?guild_id={self.guild_id}",
            bridge=True,
        )

    async def audit(self, room_id: int, stage: str, detail: str | None = None) -> None:
        try:
            await self.request(
                "POST",
                f"{self.bridge_url}/recorder/audit",
                bridge=True,
                json={
                    "guild_id": self.guild_id,
                    "room_id": room_id,
                    "recorder_id": self.recorder_id,
                    "stage": stage,
                    "detail": detail,
                },
            )
        except Exception as error:
            # Audit reporting is diagnostic and must never stop a recording.
            print(f"Could not persist recording audit for room {room_id}: {error}")

    def candidate(self, payload, *, exclude_room=None):
        active_season = payload.get("active_season") or {}
        eligibility_mode = str(
            active_season.get("eligibility_mode") or "prefix"
        ).casefold()
        season_prefix = str(
            (active_season.get("required_prefix") or "")
            if "active_season" in payload
            else self.season_prefix
        ).strip().casefold()
        if eligibility_mode != "linked" and not season_prefix:
            return None
        reported_rule = (
            "linked tournament roster"
            if eligibility_mode == "linked"
            else season_prefix
        )
        if reported_rule != self.reported_season_prefix:
            print(f"Following Pbot's active season eligibility: {reported_rule}")
            self.reported_season_prefix = reported_rule
        links = payload.get("account_links") or {}
        voice_channels = payload.get("voice_channels") or []
        claimed_rooms = {
            int(claim["room_id"])
            for claim in payload.get("room_claims") or []
            if str(claim.get("recorder_id") or "") == self.recorder_id
        }
        cancelled_rooms = {
            int(item["room_id"])
            for item in payload.get("cancelled_rooms") or []
            if item.get("room_id") is not None
        }
        candidates = []
        for lobby in payload.get("lobbies") or []:
            try:
                room_id = int(lobby["room_id"])
                players = [str(name) for name in lobby.get("players") or []]
                status = str(lobby.get("status") or "").casefold()
                phase = str(lobby.get("phase") or "").casefold()
            except (KeyError, TypeError, ValueError):
                continue
            if (
                room_id == exclude_room
                or room_id in cancelled_rooms
                or status != "game in progress"
                or phase == "voided"
                or len(players) != 10
            ):
                continue
            if room_id not in claimed_rooms:
                continue
            qualifies = (
                all(name.casefold() in links for name in players)
                if eligibility_mode == "linked"
                else all(
                    name.casefold().startswith(season_prefix) for name in players
                )
            )
            if not qualifies:
                continue
            linked_ids = {int(links[name.casefold()]) for name in players if name.casefold() in links}
            for channel in voice_channels:
                overlap = linked_ids.intersection(int(value) for value in channel.get("member_ids") or [])
                if len(overlap) >= 6:
                    candidates.append((len(overlap), room_id, players, int(channel["channel_id"])))
        return max(candidates, default=None)

    def persist_active_recording(self, recording: ActiveRecording) -> None:
        state = {
            "room_id": recording.room_id,
            "players": recording.players,
            "channel_id": recording.channel_id,
            "recording_id": recording.recording_id,
            "access_key": recording.access_key,
            "delete_key": recording.delete_key,
            "started_at": recording.started_at,
        }
        temporary = self.active_state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temporary.replace(self.active_state_path)

    def read_active_recording(self) -> ActiveRecording | None:
        if not self.active_state_path.is_file():
            return None
        try:
            state = json.loads(self.active_state_path.read_text(encoding="utf-8"))
            return ActiveRecording(
                room_id=int(state["room_id"]),
                players=[str(name) for name in state.get("players") or []],
                channel_id=int(state["channel_id"]),
                recording_id=str(state["recording_id"]),
                access_key=str(state["access_key"]),
                delete_key=str(state.get("delete_key") or ""),
                started_at=float(state["started_at"]),
            )
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            print(f"Ignoring invalid persisted Craig session state: {error}")
            return None

    def clear_active_recording_state(self) -> None:
        self.active_state_path.unlink(missing_ok=True)
        self.active_state_path.with_suffix(".tmp").unlink(missing_ok=True)

    async def recover_craig_conflict(self, candidate) -> bool:
        """Adopt a known session, or discard an untracked Craig orphan."""
        _, room_id, players, channel_id = candidate
        status = await self.request(
            "GET",
            f"{self.control_url}/recordings/{self.guild_id}",
        )
        if not status.get("active"):
            # The conflicting session ended between the 409 and this check.
            self.clear_active_recording_state()
            return False

        persisted = self.read_active_recording()
        status_recording_id = str(status.get("id") or "")
        try:
            status_channel_id = int(status.get("channelId"))
        except (TypeError, ValueError):
            status_channel_id = 0

        if (
            persisted is not None
            and persisted.recording_id == status_recording_id
            and persisted.room_id == room_id
            and persisted.channel_id == channel_id == status_channel_id
        ):
            # Refresh the roster from the current live snapshot in case the
            # process restarted after the session file was written.
            persisted.players = players
            self.active = persisted
            self.persist_active_recording(persisted)
            print(
                f"Recovered active Craig recording {persisted.recording_id} "
                f"for room {room_id} after recorder-worker restart."
            )
            await self.audit(
                room_id,
                "voice_recording_recovered",
                f"Craig recording {persisted.recording_id} was adopted after restart.",
            )
            return True

        # Craig may finish joining voice even when its shard response times
        # out. In that case start() receives an error before it can persist
        # the returned metadata, and the next start attempt receives a 409.
        # A fresh recording in the requested channel is the session we just
        # started, not an orphan. Adopt it instead of disconnecting Craig.
        started_at = None
        if status.get("startedAt"):
            try:
                started_at = datetime.fromisoformat(
                    str(status["startedAt"]).replace("Z", "+00:00")
                ).timestamp()
            except (TypeError, ValueError):
                pass
        matching_fresh_start = (
            status_channel_id == channel_id
            and started_at is not None
            and time.time() - started_at
            <= self.craig_start_recovery_grace_seconds
        )
        if matching_fresh_start:
            access_key = str(status.get("accessKey") or "")
            if not status_recording_id or not access_key:
                # Preserve the live recording while Craig is rolling out the
                # richer status response. Retrying is safer than deleting a
                # session that matches the room we are actively starting.
                raise RuntimeError(
                    "Craig started the requested voice recording but its "
                    "recovery metadata is temporarily unavailable"
                )
            recovered = ActiveRecording(
                room_id=room_id,
                players=players,
                channel_id=channel_id,
                recording_id=status_recording_id,
                access_key=access_key,
                delete_key=str(status.get("deleteKey") or ""),
                started_at=started_at,
            )
            self.active = recovered
            self.persist_active_recording(recovered)
            print(
                f"Adopted Craig recording {status_recording_id} for room "
                f"{room_id} after its start response timed out."
            )
            await self.audit(
                room_id,
                "voice_recording_start_recovered",
                (
                    f"Adopted Craig recording {status_recording_id} after "
                    "the original start response was lost."
                ),
            )
            return True

        stale_room_id = persisted.room_id if persisted is not None else None
        stale_recording_id = status_recording_id or "unknown"
        print(
            f"Craig recording {stale_recording_id} is active but is not tracked "
            "by this recorder-worker; discarding the orphaned session."
        )
        await self.request(
            "POST",
            f"{self.control_url}/recordings/stop",
            json={"guildId": str(self.guild_id), "discard": True},
        )
        self.clear_active_recording_state()
        removed = (
            self.discard_room_media(stale_room_id)
            if stale_room_id is not None
            else 0
        )
        await self.audit(
            stale_room_id or room_id,
            "voice_orphan_discarded",
            (
                f"Discarded untracked Craig recording {stale_recording_id}; "
                f"deleted {removed} bytes of recorder-worker media."
            ),
        )
        return False

    async def start(self, candidate, payload):
        _, room_id, players, channel_id = candidate
        config = payload.get("recording_config") or {}
        body = {
            "guildId": str(self.guild_id),
            "channelId": str(channel_id),
        }
        if config.get("output_channel_id"):
            body["postChannelId"] = str(config["output_channel_id"])
        try:
            result = await self.request(
                "POST", f"{self.control_url}/recordings/start", json=body
            )
        except RecorderRequestError as error:
            if error.status != 409:
                raise
            if await self.recover_craig_conflict(candidate):
                return
            # Craig has finished deleting the orphan at this point. Retry the
            # intended room once in the same tick instead of entering a 409 loop.
            await asyncio.sleep(0.5)
            result = await self.request(
                "POST", f"{self.control_url}/recordings/start", json=body
            )
        if not result.get("id") or not result.get("accessKey"):
            raise RuntimeError(
                "Craig started without returning recording metadata; redeploy "
                "the Craig async control-response fix."
            )
        self.active = ActiveRecording(
            room_id=room_id,
            players=players,
            channel_id=channel_id,
            recording_id=result["id"],
            access_key=result["accessKey"],
            delete_key=str(result.get("deleteKey") or ""),
            started_at=(
                datetime.fromisoformat(str(result["startedAt"]).replace("Z", "+00:00")).timestamp()
                if result.get("startedAt")
                else time.time()
            ),
        )
        self.persist_active_recording(self.active)
        print(f"Recording room {room_id} in Discord voice channel {channel_id}.")
        await self.audit(
            room_id,
            "voice_recording_started",
            f"Discord voice channel {channel_id}; Craig recording {result['id']}.",
        )

    async def stop(self, *, discard: bool):
        assert self.active is not None
        current = self.active
        result = await self.request(
            "POST",
            f"{self.control_url}/recordings/stop",
            json={"guildId": str(self.guild_id), "discard": discard},
        )
        self.active = None
        self.clear_active_recording_state()
        if discard:
            print(f"Discarded abandoned room {current.room_id}.")
            await self.audit(current.room_id, "voice_recording_discarded")
            return
        await self.audit(current.room_id, "voice_recording_stopped")
        self.spawn(self._prepare_audio_handoff(current, result))
        print(f"Room {current.room_id} stopped; audio processing continues in the background.")

    def discard_room_media(self, room_id: int) -> int:
        removed_bytes = 0
        patterns = (
            f"*room-{room_id}-*",
            f"room-{room_id}-*",
        )
        for root in {self.video_dir, self.output_dir, self.final_dir}:
            if not root.exists():
                continue
            seen: set[Path] = set()
            for pattern in patterns:
                for path in root.rglob(pattern):
                    if path in seen or not path.is_file():
                        continue
                    seen.add(path)
                    try:
                        removed_bytes += path.stat().st_size
                        path.unlink(missing_ok=True)
                    except OSError as error:
                        print(f"Could not delete cancelled room media {path}: {error}")
        return removed_bytes

    async def _prepare_audio_handoff(self, current: ActiveRecording, result: dict):
        # Craig can acknowledge a stop before its asynchronous control response
        # contains the recording metadata. The start response is already
        # persisted, so use it as the authoritative fallback instead of losing
        # the completed handoff with KeyError('id').
        recording_id = str(result.get("id") or current.recording_id)
        access_key = str(result.get("accessKey") or current.access_key)
        delete_key = str(result.get("deleteKey") or current.delete_key)
        if not recording_id or not access_key:
            raise RuntimeError(
                f"Craig stopped room {current.room_id} without recording metadata."
            )
        metadata = {
            "room_id": current.room_id,
            "discord_voice_channel_id": current.channel_id,
            "recording_id": recording_id,
            "access_key": access_key,
            "delete_key": delete_key,
            "completed_at": time.time(),
            "voice_started_at": current.started_at,
        }
        path = self.output_dir / f"room-{current.room_id}-craig.json"
        path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        print(f"Queued completed room {current.room_id} for audio mixing and upload.")
        self.processing_handoffs.add(path)
        await self._process_handoff(path)

    def matching_video(self, room_id: int) -> Path | None:
        if not self.video_dir.exists():
            return None
        matches = [
            path
            for path in self.video_dir.rglob(f"proavalon-room-{room_id}-*.mp4")
            if ".converting." not in path.name and path.stat().st_size > 0
        ]
        return max(matches, key=lambda path: path.stat().st_mtime, default=None)

    def combine_recording(
        self,
        video_path: Path,
        audio_path: Path,
        room_id: int,
        voice_started_at: float | None = None,
    ) -> Path:
        destination = self.final_dir / f"proavalon-room-{room_id}-complete.mp4"
        if destination.is_file() and destination.stat().st_size > 0:
            return destination
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("FFmpeg is not installed or is not available in PATH")
        timing_path = video_path.with_suffix(".timing.json")
        timestamp_offset = 0.0
        if voice_started_at is not None and timing_path.is_file():
            try:
                timing = json.loads(timing_path.read_text(encoding="utf-8"))
                timestamp_offset = (
                    float(timing["game_started_at"]) - voice_started_at
                )
                if abs(timestamp_offset) > 120:
                    print(
                        f"Ignoring implausible room {room_id} synchronization "
                        f"offset {timestamp_offset:+.3f}s."
                    )
                    timestamp_offset = 0.0
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                print(f"Could not read room {room_id} timing metadata: {error}")
        # A positive effective offset trims leading audio; a negative one
        # delays audio. Subtracting a positive correction therefore moves the
        # audio later without discarding the timestamp-based alignment.
        audio_offset = timestamp_offset - self.audio_sync_correction_seconds
        audio_input = ["-i", str(audio_path)]
        if audio_offset > 0:
            audio_input = ["-ss", f"{audio_offset:.3f}", "-i", str(audio_path)]
        elif audio_offset < 0:
            audio_input = ["-itsoffset", f"{-audio_offset:.3f}", "-i", str(audio_path)]
        print(
            f"Synchronizing room {room_id} Discord audio to browser video "
            f"(timestamp offset {timestamp_offset:+.3f}s, "
            f"audio correction {self.audio_sync_correction_seconds:+.3f}s, "
            f"effective offset {audio_offset:+.3f}s)."
        )
        subprocess.run(
            [
                ffmpeg, "-y", "-i", str(video_path), *audio_input,
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k", "-shortest", str(destination),
            ],
            check=True,
        )
        return destination

    @staticmethod
    def youtube_quota_reset_delay() -> int:
        """Seconds until shortly after YouTube's next midnight-Pacific reset."""
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        reset = (now + timedelta(days=1)).replace(
            hour=0, minute=5, second=0, microsecond=0
        )
        return max(300, int((reset - now).total_seconds()))

    async def upload_to_youtube(
        self,
        final_path: Path,
        room_id: int,
        metadata: dict,
        metadata_path: Path,
    ) -> str:
        # Persist the resumable session before transferring any bytes. A
        # container restart or transient network failure can then resume the
        # same YouTube upload instead of consuming another videos.insert call.
        upload_url = str(metadata.get("youtube_upload_url") or "")
        video_id = str(metadata.get("youtube_video_id") or "")
        if video_id:
            complete = await self.request(
                "POST",
                f"{self.bridge_url}/recorder/youtube/uploads/complete",
                bridge=True,
                json={
                    "guild_id": self.guild_id,
                    "room_id": room_id,
                    "video_id": video_id,
                },
            )
            return str(complete["youtube_url"])

        if not upload_url:
            start = await self.request(
                "POST",
                f"{self.bridge_url}/recorder/youtube/uploads/start",
                bridge=True,
                json={
                    "guild_id": self.guild_id,
                    "room_id": room_id,
                    "file_size": final_path.stat().st_size,
                },
            )
        else:
            start = {"upload_url": upload_url}
        if start.get("already_complete"):
            youtube_url = str(start["youtube_url"])
            video_id = youtube_url.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0]
            complete = await self.request(
                "POST",
                f"{self.bridge_url}/recorder/youtube/uploads/complete",
                bridge=True,
                json={
                    "guild_id": self.guild_id,
                    "room_id": room_id,
                    "video_id": video_id,
                },
            )
            return str(complete["youtube_url"])
        upload_url = str(start["upload_url"])
        if metadata.get("youtube_upload_url") != upload_url:
            metadata["youtube_upload_url"] = upload_url
            metadata_path.write_text(
                json.dumps(metadata, indent=2), encoding="utf-8"
            )
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None),
            connector=aiohttp.TCPConnector(ssl=self.ssl_context),
        ) as upload_session:
            with final_path.open("rb") as video:
                async with upload_session.put(
                    upload_url,
                    data=video,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(final_path.stat().st_size),
                    },
                ) as response:
                    result = await response.json(content_type=None)
                    if response.status not in {200, 201} or not result.get("id"):
                        if response.status in {404, 410}:
                            metadata.pop("youtube_upload_url", None)
                            metadata_path.write_text(
                                json.dumps(metadata, indent=2), encoding="utf-8"
                            )
                        raise RuntimeError(
                            result.get("error", {}).get("message")
                            or f"YouTube upload failed with HTTP {response.status}"
                        )
        video_id = str(result["id"])
        metadata["youtube_video_id"] = video_id
        metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        complete = await self.request(
            "POST",
            f"{self.bridge_url}/recorder/youtube/uploads/complete",
            bridge=True,
            json={
                "guild_id": self.guild_id,
                "room_id": room_id,
                "video_id": video_id,
            },
        )
        return str(complete["youtube_url"])

    async def delete_craig_recording(
        self, recording_id: str, access_key: str, delete_key: str
    ) -> None:
        """Release Craig's raw source only after YouTube confirms the upload."""
        assert self.session is not None
        url = f"{self.ferret_url}/api/v1/recordings/{quote(recording_id)}"
        async with self.session.delete(
            url,
            params={"key": access_key, "delete": delete_key},
        ) as response:
            if response.status == 404:
                return
            if response.status >= 400:
                try:
                    payload = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, json.JSONDecodeError):
                    payload = {}
                raise RuntimeError(
                    (payload.get("error") if isinstance(payload, dict) else None)
                    or f"Craig source cleanup failed with HTTP {response.status}"
                )

    async def _process_handoff(self, metadata_path: Path) -> None:
        async with self.media_pipeline_lock:
            room_id = None
            metadata: dict = {}
            upload_attempted = False
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                if metadata.get("youtube_url"):
                    if metadata.get("cleanup_after_upload"):
                        if metadata.get("delete_key") and not metadata.get("craig_deleted"):
                            await self.delete_craig_recording(
                                str(metadata["recording_id"]),
                                str(metadata["access_key"]),
                                str(metadata["delete_key"]),
                            )
                            metadata["craig_deleted"] = True
                            metadata_path.write_text(
                                json.dumps(metadata, indent=2), encoding="utf-8"
                            )
                        self.cleanup_completed_recording(metadata_path, metadata)
                    return
                room_id = int(metadata["room_id"])
                # YouTube may have accepted the video even if Pbot's completion
                # callback failed. In that case the large local media is no
                # longer needed; retry only the inexpensive callback metadata.
                if metadata.get("youtube_video_id"):
                    upload_attempted = True
                    youtube_url = await self.upload_to_youtube(
                        self.final_dir / f"proavalon-room-{room_id}-complete.mp4",
                        room_id,
                        metadata,
                        metadata_path,
                    )
                    metadata["youtube_url"] = youtube_url
                    metadata["cleanup_after_upload"] = True
                    metadata_path.write_text(
                        json.dumps(metadata, indent=2), encoding="utf-8"
                    )
                    self.cleanup_completed_recording(metadata_path, metadata)
                    await self.audit(room_id, "media_cleanup_completed")
                    return
                audio_path = Path(str(metadata.get("mixed_mp3") or ""))
                if not audio_path.is_file():
                    await self.audit(room_id, "audio_mix_started")
                    audio_path = await self.create_mixed_mp3(
                        str(metadata["recording_id"]),
                        str(metadata["access_key"]),
                        room_id,
                    )
                    metadata["mixed_mp3"] = str(audio_path)
                    metadata_path.write_text(
                        json.dumps(metadata, indent=2), encoding="utf-8"
                    )
                    await self.audit(room_id, "audio_mix_completed", str(audio_path))
                video_path = self.matching_video(room_id)
                if video_path is None:
                    completed_at = float(metadata.get("completed_at") or time.time())
                    if time.time() - completed_at >= self.incomplete_retention_seconds:
                        if metadata.get("delete_key"):
                            await self.delete_craig_recording(
                                str(metadata["recording_id"]),
                                str(metadata["access_key"]),
                                str(metadata["delete_key"]),
                            )
                        self.cleanup_completed_recording(
                            metadata_path, metadata, reason="incomplete"
                        )
                        print(
                            f"Discarded incomplete room {room_id}: no browser video "
                            "was produced."
                        )
                        await self.audit(
                            room_id,
                            "incomplete_media_discarded",
                            "No browser video was produced.",
                        )
                        return
                    # Do not let a video that is still converting block later
                    # completed rooms from being inspected.
                    self.handoff_retry_at[metadata_path] = time.monotonic() + 10
                    return
                await self.audit(room_id, "final_merge_started")
                final_path = await asyncio.to_thread(
                    self.combine_recording,
                    video_path,
                    audio_path,
                    room_id,
                    float(metadata["voice_started_at"])
                    if metadata.get("voice_started_at") is not None
                    else None,
                )
                await self.audit(room_id, "final_video_created", str(final_path))
                upload_attempted = True
                youtube_url = await self.upload_to_youtube(
                    final_path, room_id, metadata, metadata_path
                )
                metadata["final_mp4"] = str(final_path)
                metadata["youtube_url"] = youtube_url
                metadata["cleanup_after_upload"] = True
                metadata_path.write_text(
                    json.dumps(metadata, indent=2), encoding="utf-8"
                )
                print(f"Uploaded room {room_id} to YouTube: {youtube_url}")
                if metadata.get("delete_key"):
                    await self.delete_craig_recording(
                        str(metadata["recording_id"]),
                        str(metadata["access_key"]),
                        str(metadata["delete_key"]),
                    )
                    metadata["craig_deleted"] = True
                    metadata_path.write_text(
                        json.dumps(metadata, indent=2), encoding="utf-8"
                    )
                    print(f"Deleted Craig source recording for room {room_id}.")
                self.cleanup_completed_recording(metadata_path, metadata)
                await self.audit(room_id, "media_cleanup_completed")
                self.handoff_retry_at.pop(metadata_path, None)
                self.handoff_attempts.pop(metadata_path, None)
            except Exception as error:
                attempts = self.handoff_attempts.get(metadata_path, 0) + 1
                self.handoff_attempts[metadata_path] = attempts
                error_text = str(error).strip()
                if not error_text:
                    error_text = f"{type(error).__name__}: {error!r}"
                quota_exhausted = (
                    "HTTP 429" in error_text
                    and "Video Uploads" in error_text
                    and "Quota exceeded" in error_text
                )
                channel_upload_limited = (
                    "HTTP 400" in error_text
                    and "user has exceeded the number of videos"
                    in error_text.casefold()
                )
                youtube_authorization_unavailable = (
                    "youtube authorization could not be refreshed"
                    in error_text.casefold()
                )
                source_missing = (
                    isinstance(error, RecorderRequestError)
                    and error.status == 404
                    and "recording not found" in error_text.casefold()
                )
                try:
                    # Legacy handoff files may predate the completed_at field.
                    # Their file timestamp is the best available age signal;
                    # defaulting to the current time would make them immortal.
                    completed_at = float(
                        metadata.get("completed_at")
                        or metadata_path.stat().st_mtime
                    )
                except (OSError, TypeError, ValueError):
                    completed_at = time.time()
                expired_before_upload = (
                    not upload_attempted
                    and attempts >= self.upload_max_attempts
                    and time.time() - completed_at >= self.incomplete_retention_seconds
                )
                if source_missing or expired_before_upload:
                    reason = "craig_source_missing" if source_missing else "handoff_expired"
                    detail = (
                        error_text
                        or "Craig audio handoff repeatedly failed without an error message."
                    )
                    self.cleanup_completed_recording(
                        metadata_path, metadata, reason=reason
                    )
                    self.handoff_retry_at.pop(metadata_path, None)
                    self.handoff_attempts.pop(metadata_path, None)
                    print(
                        f"Discarded stale room {room_id} handoff: {detail}"
                    )
                    if room_id is not None:
                        await self.audit(
                            room_id, "incomplete_media_discarded", detail
                        )
                    return
                if upload_attempted:
                    persistent_attempts = int(metadata.get("upload_failure_attempts") or 0) + 1
                    metadata["upload_failure_attempts"] = persistent_attempts

                    # A saved video ID proves YouTube has the bytes already.
                    # Remove the large files now and retain only metadata needed
                    # to retry Pbot's completion callback.
                    if metadata.get("youtube_video_id"):
                        self.cleanup_recording_media(metadata)
                    elif quota_exhausted or channel_upload_limited or (
                        persistent_attempts >= self.upload_max_attempts
                        and (
                            not youtube_authorization_unavailable
                            or time.time() - completed_at
                            >= self.orphan_retention_seconds
                        )
                    ):
                        cleanup_error = None
                        if metadata.get("delete_key"):
                            try:
                                await self.delete_craig_recording(
                                    str(metadata["recording_id"]),
                                    str(metadata["access_key"]),
                                    str(metadata["delete_key"]),
                                )
                            except Exception as error:
                                cleanup_error = str(error)
                        reason = (
                            "youtube_limit"
                            if quota_exhausted or channel_upload_limited
                            else (
                                "youtube_auth_expired"
                                if youtube_authorization_unavailable
                                else "upload_failed"
                            )
                        )
                        self.cleanup_completed_recording(
                            metadata_path, metadata, reason=reason
                        )
                        self.handoff_retry_at.pop(metadata_path, None)
                        self.handoff_attempts.pop(metadata_path, None)
                        detail = (
                            f"Discarded after {persistent_attempts} failed upload "
                            f"attempt(s): {error_text}"
                        )
                        if cleanup_error:
                            detail += f"; Craig cleanup also failed: {cleanup_error}"
                        print(f"Room {room_id} {detail}")
                        if room_id is not None:
                            await self.audit(
                                room_id, "failed_upload_media_discarded", detail
                            )
                        return

                    metadata_path.write_text(
                        json.dumps(metadata, indent=2), encoding="utf-8"
                    )

                retry_seconds = min(300, 2 ** min(attempts, 8))
                retry_message = f"Retrying in {retry_seconds} seconds."
                self.handoff_retry_at[metadata_path] = time.monotonic() + retry_seconds
                room_label = str(room_id) if room_id is not None else metadata_path.name
                print(
                    f"Room {room_label} recording handoff failed: {error_text}. "
                    + retry_message
                )
                if room_id is not None:
                    await self.audit(room_id, "handoff_failed", error_text)
            finally:
                self.processing_handoffs.discard(metadata_path)

    def _managed_media_roots(self) -> tuple[Path, ...]:
        return (
            self.video_dir.resolve(),
            self.output_dir.resolve(),
            self.final_dir.resolve(),
        )

    def _safe_unlink(self, path: Path) -> int:
        try:
            resolved = path.resolve()
            if not any(resolved.is_relative_to(root) for root in self._managed_media_roots()):
                return 0
            if not resolved.is_file():
                return 0
            size = resolved.stat().st_size
            resolved.unlink()
            return size
        except OSError:
            return 0

    def cleanup_completed_recording(
        self, metadata_path: Path, metadata: dict, *, reason: str = "uploaded"
    ) -> None:
        freed = self.cleanup_recording_media(metadata)
        freed += self._safe_unlink(metadata_path)
        try:
            room_id = int(metadata["room_id"])
        except (KeyError, TypeError, ValueError):
            return
        print(
            f"Cleaned {reason} room {room_id} media "
            f"({freed / (1024 * 1024):.1f} MiB freed)."
        )

    def cleanup_recording_media(self, metadata: dict) -> int:
        """Delete large local media while optionally preserving retry metadata."""
        try:
            room_id = int(metadata["room_id"])
        except (KeyError, TypeError, ValueError):
            return 0
        paths = {
            Path(str(metadata.get("mixed_mp3") or "")),
            Path(str(metadata.get("final_mp4") or "")),
            self.final_dir / f"proavalon-room-{room_id}-complete.mp4",
        }
        if self.video_dir.exists():
            paths.update(self.video_dir.rglob(f"proavalon-room-{room_id}-*"))
        return sum(self._safe_unlink(path) for path in paths if str(path))

    def cleanup_orphaned_media(self) -> None:
        protected: set[Path] = set()
        for metadata_path in self.output_dir.glob("room-*-craig.json"):
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if (
                metadata.get("youtube_url")
                and metadata.get("cleanup_after_upload")
                and (not metadata.get("delete_key") or metadata.get("craig_deleted"))
            ):
                self.cleanup_completed_recording(metadata_path, metadata)
                continue
            protected.add(metadata_path.resolve())
            for key in ("mixed_mp3", "final_mp4"):
                value = str(metadata.get(key) or "")
                if value:
                    protected.add(Path(value).resolve())
            try:
                room_id = int(metadata["room_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if self.video_dir.exists():
                protected.update(
                    path.resolve()
                    for path in self.video_dir.rglob(f"proavalon-room-{room_id}-*")
                )

        cutoff = time.time() - self.orphan_retention_seconds
        candidates: list[Path] = []
        if self.video_dir.exists():
            candidates.extend(path for path in self.video_dir.rglob("*") if path.is_file())
        candidates.extend(self.output_dir.glob("proavalon-room-*-audio.mp3"))
        candidates.extend(self.final_dir.glob("proavalon-room-*-complete.mp4"))
        freed = 0
        removed = 0
        for path in candidates:
            try:
                if path.resolve() in protected or path.stat().st_mtime >= cutoff:
                    continue
            except OSError:
                continue
            size = self._safe_unlink(path)
            if size:
                freed += size
                removed += 1
        if removed:
            print(
                f"Cleaned {removed} orphaned recorder files older than "
                f"{self.orphan_retention_seconds // 3600}h "
                f"({freed / (1024 * 1024):.1f} MiB freed)."
            )

    def process_handoffs(self) -> None:
        now = time.monotonic()
        if self.processing_handoffs:
            return
        candidates = sorted(
            self.output_dir.glob("room-*-craig.json"),
            key=lambda path: path.stat().st_mtime,
        )
        for metadata_path in candidates:
            if metadata_path in self.processing_handoffs:
                continue
            if now < self.handoff_retry_at.get(metadata_path, 0.0):
                continue
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            try:
                persistent_retry_after = float(
                    metadata.get("youtube_retry_after") or 0
                )
            except (TypeError, ValueError):
                persistent_retry_after = 0
            persistent_wait = persistent_retry_after - time.time()
            if persistent_wait > 0:
                self.handoff_retry_at[metadata_path] = (
                    time.monotonic() + persistent_wait
                )
                continue
            if metadata.get("youtube_url"):
                if metadata.get("cleanup_after_upload") and (
                    not metadata.get("delete_key") or metadata.get("craig_deleted")
                ):
                    self.cleanup_completed_recording(metadata_path, metadata)
                    continue
            self.processing_handoffs.add(metadata_path)
            self.spawn(self._process_handoff(metadata_path))
            # Strictly process one completed match at a time, oldest first.
            return

    def has_recording_capacity(self) -> bool:
        if self.minimum_free_bytes <= 0:
            return True
        roots = {self.video_dir, self.output_dir, self.final_dir}
        try:
            free_bytes = min(shutil.disk_usage(root).free for root in roots)
        except OSError:
            return True
        if free_bytes >= self.minimum_free_bytes:
            return True
        now = time.monotonic()
        if now >= self.next_space_warning_at:
            self.next_space_warning_at = now + 60
            print(
                "Recorder storage is critically low "
                f"({free_bytes / (1024**3):.2f} GiB free); prioritizing pending "
                "uploads before starting another recording."
            )
        return False

    async def create_mixed_mp3(self, recording_id: str, access_key: str, room_id: int) -> Path:
        job_url = f"{self.ferret_url}/api/v1/recordings/{recording_id}/job?key={access_key}"
        await self.request(
            "POST",
            job_url,
            json={"type": "recording", "options": {"container": "mix", "format": "mp3"}},
            headers={},
        )
        deadline = time.monotonic() + 15 * 60
        while time.monotonic() < deadline:
            assert self.session is not None
            async with self.session.get(job_url) as response:
                payload = await response.json(content_type=None)
            if response.status >= 400:
                raise RuntimeError(payload.get("error") or "Could not read Craig processing job")
            job = payload.get("job") or {}
            if job.get("status") == "error":
                raise RuntimeError("Craig failed to create the mixed MP3")
            if job.get("status") == "complete" and job.get("outputFileName"):
                source = self.craig_data_dir / "downloads" / job["outputFileName"]
                for _ in range(20):
                    if source.is_file():
                        destination = self.output_dir / f"proavalon-room-{room_id}-audio.mp3"
                        shutil.copy2(source, destination)
                        print(f"Mixed MP3 ready: {destination}")
                        return destination
                    await asyncio.sleep(0.5)
                destination = self.output_dir / f"proavalon-room-{room_id}-audio.mp3"
                download_url = (
                    f"{self.ferret_url}/dl/{quote(str(job['outputFileName']))}"
                )
                assert self.session is not None
                async with self.session.get(download_url) as download:
                    if download.status >= 400:
                        raise RuntimeError(
                            "Craig completed the mix but its audio download was unavailable"
                        )
                    with destination.open("wb") as output:
                        async for chunk in download.content.iter_chunked(1024 * 1024):
                            output.write(chunk)
                print(f"Mixed MP3 downloaded: {destination}")
                return destination
            await asyncio.sleep(1)
        raise TimeoutError("Craig did not finish the mixed MP3 within 15 minutes")

    async def tick(self):
        payload = await self.snapshot()
        self.process_handoffs()
        now = time.monotonic()
        if now >= self.next_cleanup_at:
            self.next_cleanup_at = now + 600
            self.cleanup_orphaned_media()
        config = payload.get("recording_config") or {}
        if self.active is None:
            if config.get("enabled"):
                candidate = self.candidate(payload)
                if candidate and self.has_recording_capacity():
                    await self.start(candidate, payload)
            return

        current = self.active
        cancelled = current.room_id in {
            int(item["room_id"])
            for item in payload.get("cancelled_rooms") or []
            if item.get("room_id") is not None
        }
        if cancelled:
            room_id = current.room_id
            await self.stop(discard=True)
            removed = self.discard_room_media(room_id)
            await self.audit(
                room_id,
                "voice_admin_discarded",
                f"Deleted {removed} bytes of recorder-worker media.",
            )
            print(
                f"Administrator cancelled room {room_id}; Craig and "
                f"{removed / (1024**2):.1f} MiB of media were discarded."
            )
            return
        lobby = next((item for item in payload.get("lobbies") or [] if int(item.get("room_id", -1)) == current.room_id), None)
        now = time.monotonic()
        status = str((lobby or {}).get("status") or "").casefold()
        phase = str((lobby or {}).get("phase") or "").casefold()
        archived = current.room_id in {
            int(room_id) for room_id in payload.get("archived_room_ids") or []
        }
        if status == "voided" or phase == "voided":
            room_id = current.room_id
            await self.stop(discard=True)
            removed = self.discard_room_media(room_id)
            await self.audit(
                room_id,
                "voice_game_voided",
                f"Deleted {removed} bytes of recorder-worker media.",
            )
            print(
                f"Room {room_id} was voided on ProAvalon; Craig and "
                f"{removed / (1024**2):.1f} MiB of media were discarded."
            )
            return
        if (status == "finished" or archived) and current.postgame_deadline is None:
            current.postgame_deadline = now + 30
            current.invalid_since = None
            if archived and status != "finished":
                print(
                    f"Pbot archived room {current.room_id}; using the archive "
                    "as the audio completion fallback."
                )
                await self.audit(
                    current.room_id,
                    "voice_archive_completion_fallback",
                )
            print(f"Room {current.room_id} finished; recording 30 seconds postgame.")

        # A replacement claim is permission to hand off only after the
        # current room is confirmed finished. This prevents a newly reserved
        # lobby from pulling Craig out of an active game's voice channel.
        if current.postgame_deadline is not None:
            replacement = self.candidate(payload, exclude_room=current.room_id)
            if replacement:
                returning = len(
                    {p.casefold() for p in current.players}.intersection(
                        p.casefold() for p in replacement[2]
                    )
                )
                if returning >= 3:
                    await self.stop(discard=False)
                    await self.start(replacement, payload)
                    return

        # ProAvalon can leave an abandoned room marked "game in progress"
        # after most players have moved to another lobby. The old room can
        # still report ten names indefinitely, so player-count abandonment
        # alone cannot recover. A majority-roster replacement is conclusive.
        if current.postgame_deadline is None:
            replacement = self.candidate(payload, exclude_room=current.room_id)
            if replacement:
                returning = len(
                    {p.casefold() for p in current.players}.intersection(
                        p.casefold() for p in replacement[2]
                    )
                )
                if returning >= self.abandoned_replacement_overlap:
                    old_room_id = current.room_id
                    await self.stop(discard=True)
                    await self.audit(
                        old_room_id,
                        "voice_abandoned_for_replacement",
                        f"Replacement room {replacement[1]} with "
                        f"{returning} returning players.",
                    )
                    await self.start(replacement, payload)
                    return

        if current.postgame_deadline is not None:
            if now >= current.postgame_deadline:
                await self.stop(discard=False)
            return

        if time.time() - current.started_at >= self.max_game_seconds:
            room_id = current.room_id
            await self.stop(discard=True)
            await self.audit(
                room_id,
                "voice_recording_safety_timeout",
                f"Exceeded {self.max_game_seconds} seconds.",
            )
            return

        try:
            count = int(lobby.get("player_count")) if lobby else None
        except (TypeError, ValueError):
            count = None
        invalid = lobby is None or count is None or count <= 4
        if invalid and current.invalid_since is None:
            current.invalid_since = now
        elif not invalid:
            current.invalid_since = None
        elif now - current.invalid_since >= self.started_game_grace_seconds:
            await self.stop(discard=True)

    async def run(self):
        timeout = aiohttp.ClientTimeout(total=15)
        connector = aiohttp.TCPConnector(ssl=self.ssl_context)
        async with aiohttp.ClientSession(
            timeout=timeout, connector=connector
        ) as session:
            self.session = session
            print("Automatic ProAvalon audio controller is running.")
            while True:
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    print(f"Controller check failed temporarily: {error}")
                await asyncio.sleep(1)


if __name__ == "__main__":
    try:
        asyncio.run(Controller().run())
    except KeyboardInterrupt:
        print("Automatic audio controller stopped.")
