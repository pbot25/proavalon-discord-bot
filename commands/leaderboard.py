import asyncio
import math
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database.ratings import get_cached_rating
from database.account_links import get_registered_players_with_links
from database.leaderboard_profiles import (
    load_profile_snapshots,
    save_profile_snapshot,
)
from database.voting_metrics import get_season_voting_metrics
from database.assassination_stats import get_season_merlin_shot_stats
from database.social_stats import get_season_matches
from database.seasons import (
    get_active_season,
    season_display_name,
)
from database.settings import (
    disable_daily_leaderboard,
    get_daily_leaderboard_configs,
    get_enabled_daily_leaderboards,
    get_guild_timezone,
    set_live_leaderboard_message,
    set_daily_leaderboard_config,
    set_guild_timezone,
)
from proavalon.rating_tracker import ProAvalonRatingTracker
from proavalon.profile_scraper import (
    PlayerProfile,
    ProAvalonError,
    ProAvalonLoginError,
    ProAvalonUserNotFound,
)
from utils.permissions import bot_admin_only


PAGE_SIZE = 15
DEFAULT_MINIMUM_GAMES = 5
DEFAULT_LIVE_MINIMUM_GAMES = 20

# Leaderboard commands never wait on ProAvalon. Website profiles are refreshed
# separately and persisted; command execution is a database read plus sorting.
LEADERBOARD_CACHE_SECONDS = 15 * 60

# If the daily scheduled post happens right after another refresh, reuse
# that very recent refresh instead of scraping everyone twice.
DAILY_REFRESH_GRACE_SECONDS = 5 * 60


LEADERBOARD_CHOICES = [
    app_commands.Choice(
        name="Total Time Played",
        value="total_time",
    ),
    app_commands.Choice(
        name="Most Games Played",
        value="games_played",
    ),
    app_commands.Choice(name="Rating", value="rating"),
    app_commands.Choice(name="Crit Voting Accuracy", value="crit_accuracy"),
    app_commands.Choice(name="Crit Errors", value="crit_errors"),
    app_commands.Choice(
        name="False Merlin Shot Rate",
        value="false_merlin_shots",
    ),
    app_commands.Choice(name="Overall WR", value="overall"),
    app_commands.Choice(name="Resistance WR", value="resistance"),
    app_commands.Choice(name="Spy WR", value="spy"),
    app_commands.Choice(name="VT", value="vt"),
    app_commands.Choice(name="Lover", value="lover"),
    app_commands.Choice(name="Percival", value="percival"),
    app_commands.Choice(name="Merlin", value="merlin"),
    app_commands.Choice(name="Assassin", value="assassin"),
    app_commands.Choice(name="Morgana", value="morgana"),
    app_commands.Choice(name="Mordred", value="mordred"),
    app_commands.Choice(name="Oberon", value="oberon"),
]

# Every statistic supported by /leaderboard is also available for
# automatic daily leaderboards.
DAILY_LEADERBOARD_CHOICES = [
    choice for choice in LEADERBOARD_CHOICES
    if choice.value != "false_merlin_shots"
]

DISPLAY_NAMES = {
    "total_time": "Total Time Played",
    "games_played": "Most Games Played",
    "rating": "Rating",
    "crit_accuracy": "Crit Voting Accuracy",
    "crit_errors": "Crit Errors",
    "false_merlin_shots": "False Merlin Shot Rate",
    "overall": "Overall Win Rate",
    "resistance": "Resistance Win Rate",
    "spy": "Spy Win Rate",
    "vt": "VT Win Rate",
    "lover": "Lover Win Rate",
    "percival": "Percival Win Rate",
    "merlin": "Merlin Win Rate",
    "assassin": "Assassin Win Rate",
    "morgana": "Morgana Win Rate",
    "mordred": "Mordred Win Rate",
    "oberon": "Oberon Win Rate",
}

RATING_BRACKET_EMOJIS = {
    "unranked": "⁉️",
    "iron": "⚙️",
    "bronze": "🥉",
    "silver": "🥈",
    "gold": "🥇",
    "platinum": "🔷",
    "diamond": "💎",
    "champion": "🏆",
}

RATING_BRACKET_SCORES = {
    "iron": 0,
    "bronze": 1,
    "silver": 2,
    "gold": 3,
    "platinum": 4,
    "diamond": 5,
    "champion": 6,
}

COMMON_TIMEZONES = [
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Phoenix",
    "America/Anchorage",
    "Pacific/Honolulu",
    "America/Toronto",
    "Europe/London",
    "Europe/Paris",
    "Asia/Kolkata",
    "Asia/Tokyo",
    "Australia/Sydney",
    "UTC",
]


@dataclass
class LeaderboardEntry:
    username: str
    games: int
    wins: int
    losses: int
    rating_bracket: str | None = None
    rating: int | None = None
    rating_updated_at: str | None = None
    total_time_seconds: float | None = None
    crit_errors: int = 0

    @property
    def win_rate(self) -> float:
        if self.games == 0:
            return 0.0

        return self.wins / self.games * 100

    @property
    def rating_score(self) -> int:
        if self.rating_bracket is None:
            return -1

        return RATING_BRACKET_SCORES.get(
            self.rating_bracket.casefold(),
            -1,
        )


def format_play_time(
    seconds: float | None,
) -> str:
    """Format elapsed play time for leaderboard display."""

    if seconds is None:
        return "N/A"

    total_minutes = max(
        0,
        int(seconds // 60),
    )

    hours, minutes = divmod(
        total_minutes,
        60,
    )

    if hours == 0:
        return f"{minutes}m"

    if minutes == 0:
        return f"{hours:,}h"

    return f"{hours:,}h {minutes}m"


def get_rating_bracket_emoji(
    rating_bracket: str | None,
) -> str:
    if rating_bracket is None:
        return ""

    return RATING_BRACKET_EMOJIS.get(
        rating_bracket.casefold(),
        "",
    )


def get_role_alignment(
    profile: PlayerProfile,
    role_name: str,
) -> str | None:
    target = role_name.casefold()

    for stored_role, alignment in profile.role_alliances.items():
        if stored_role.casefold() == target:
            return alignment

    return None


def get_metric_record(
    profile: PlayerProfile,
    game_size_key: str,
    metric: str,
) -> tuple[int, int]:
    """
    Return wins/losses for a leaderboard statistic.

    Rating uses the player's overall tracked-game record for GP/WR while
    sorting by the public ProAvalon rating bracket.
    """

    roles = profile.role_stats.get(game_size_key, {})

    wins = 0
    losses = 0

    if metric == "total_time":
        # Total time played is a global account statistic rather than a
        # game-size-specific statistic. Use the global W/L record so the
        # entry also carries the account's total GP.
        return (
            profile.total_wins,
            profile.total_losses,
        )

    if metric in {"overall", "rating", "games_played"}:
        for record in roles.values():
            wins += record.wins
            losses += record.losses

        return wins, losses

    if metric in {"resistance", "spy"}:
        for role_name, record in roles.items():
            alignment = get_role_alignment(
                profile,
                role_name,
            )

            if (
                alignment is not None
                and alignment.casefold() == metric
            ):
                wins += record.wins
                losses += record.losses

        return wins, losses

    for role_name, record in roles.items():
        normalized_role = role_name.casefold()

        if metric == "vt":
            matches = normalized_role == "resistance"
        elif metric == "lover":
            matches = normalized_role in {
                "isolde",
                "tristan",
            }
        else:
            matches = normalized_role == metric

        if matches:
            wins += record.wins
            losses += record.losses

    return wins, losses


def build_leaderboard_entry(
    profile: PlayerProfile,
    game_size_key: str,
    metric: str,
) -> LeaderboardEntry:
    wins, losses = get_metric_record(
        profile=profile,
        game_size_key=game_size_key,
        metric=metric,
    )

    rating_snapshot = get_cached_rating(
        profile.username
    )

    return LeaderboardEntry(
        username=profile.username,
        games=wins + losses,
        wins=wins,
        losses=losses,
        rating_bracket=(
            rating_snapshot.rating_bracket
            if rating_snapshot is not None
            and rating_snapshot.rating_bracket is not None
            else profile.rating_bracket
        ),
        rating=(
            rating_snapshot.rating
            if rating_snapshot is not None
            else None
        ),
        rating_updated_at=(
            rating_snapshot.rating_updated_at
            if rating_snapshot is not None
            else None
        ),
        total_time_seconds=(
            profile.total_time_played_seconds
        ),
    )


def sort_entries(
    entries: list[LeaderboardEntry],
    metric: str,
) -> list[LeaderboardEntry]:
    if metric == "crit_errors":
        # Crit Errors is rate-based so players with different sample sizes are
        # compared fairly. Lower Crit Error % ranks higher.
        return sorted(
            entries,
            key=lambda entry: (
                entry.crit_errors / entry.games if entry.games else 999.0,
                entry.crit_errors,
                -entry.games,
                entry.username.casefold(),
            ),
        )

    if metric == "false_merlin_shots":
        return sorted(
            entries,
            key=lambda entry: (
                -entry.win_rate,
                -entry.wins,
                -entry.games,
                entry.username.casefold(),
            ),
        )

    if metric == "total_time":
        return sorted(
            entries,
            key=lambda entry: (
                -(
                    entry.total_time_seconds
                    if entry.total_time_seconds is not None
                    else -1
                ),
                -entry.games,
                entry.username.casefold(),
            ),
        )

    if metric == "rating":
        return sorted(
            entries,
            key=lambda entry: (
                -(
                    entry.rating
                    if entry.rating is not None
                    else -1
                ),
                -entry.win_rate,
                -entry.games,
                entry.username.casefold(),
            ),
        )

    if metric == "games_played":
        return sorted(
            entries,
            key=lambda entry: (
                -entry.games,
                -entry.win_rate,
                entry.username.casefold(),
            ),
        )

    return sorted(
        entries,
        key=lambda entry: (
            -entry.win_rate,
            -entry.games,
            entry.username.casefold(),
        ),
    )


def leaderboard_shows_tier(metric: str) -> bool:
    return metric in {"rating", "overall"}


def get_display_tier(
    entry: LeaderboardEntry,
    metric: str,
) -> str:
    """
    Return one symbol for every row on Rating/Overall leaderboards.

    Keeping the symbol in its own column prevents Discord's variable-width
    emoji rendering from shifting the username and separator columns.
    """
    if not leaderboard_shows_tier(metric):
        return ""

    emoji = get_rating_bracket_emoji(
        entry.rating_bracket
    )

    # If ProAvalon has not supplied a bracket yet, still reserve the same
    # visual slot instead of allowing this row to shift left.
    return emoji or "⁉️"


def format_tier_column(
    entry: LeaderboardEntry,
    metric: str,
) -> str:
    """
    Normalize the visual width of Discord tier emojis.

    Emoji strings do not have reliable monospace widths in Discord. The
    unranked interrobang contains a variation selector, while medal/rank
    emojis do not, so use explicit spacing rather than Python field-width
    padding.
    """
    tier = get_display_tier(entry, metric)

    # Discord renders the medal/rank emoji one monospace cell wider
    # than the interrobang in code blocks. Use one fewer literal space
    # after ranked emoji so every username begins in the same column.
    if tier == "⁉️":
        return f"{tier}   "

    return f"{tier}   "


def get_display_username(
    entry: LeaderboardEntry,
    metric: str,
) -> str:
    return entry.username


def build_page_description(
    entries: list[LeaderboardEntry],
    page: int,
    metric: str,
) -> str:
    start = page * PAGE_SIZE
    end = start + PAGE_SIZE
    page_entries = entries[start:end]

    if not page_entries:
        return "No qualifying players."

    rank_width = max(
        len("Rank"),
        len(str(len(entries))),
    )

    display_names = [
        get_display_username(entry, metric)
        for entry in page_entries
    ]

    username_width = max(
        len("Username"),
        max(len(name) for name in display_names),
    )

    games_texts = [
        f"{entry.games:,}"
        for entry in page_entries
    ]
    games_header = (
        "Votes" if metric in {"crit_accuracy", "crit_errors"}
        else "Res GP" if metric == "false_merlin_shots"
        else "GP"
    )
    games_width = max(
        len(games_header),
        max(len(text) for text in games_texts),
    )

    show_tier = leaderboard_shows_tier(metric)

    if metric == "total_time":
        metric_header = "Time"
        metric_texts = [
            format_play_time(entry.total_time_seconds)
            for entry in page_entries
        ]
    elif metric == "crit_errors":
        metric_header = "Error %"
        metric_texts = [
            f"{(entry.crit_errors / entry.games * 100):.1f}% ({entry.crit_errors})"
            if entry.games else "N/A"
            for entry in page_entries
        ]
    elif metric == "false_merlin_shots":
        metric_header = "Shots"
        metric_texts = [
            f"{entry.wins:,} ({entry.win_rate:.1f}%)"
            for entry in page_entries
        ]
    elif metric == "rating":
        metric_header = "Rating"
        metric_texts = [
            (
                f"{entry.rating:,}"
                if entry.rating is not None
                else "N/A"
            )
            for entry in page_entries
        ]
    else:
        metric_header = "WR"
        metric_texts = [
            f"{entry.win_rate:.1f}%"
            for entry in page_entries
        ]

    metric_width = max(
        len(metric_header),
        max(len(value) for value in metric_texts),
    )

    # IMPORTANT:
    # Discord emoji do not obey monospace code-block character widths.
    # Therefore Tier is intentionally the LAST column. This guarantees
    # Rank, Username, GP, and WR/Rating stay perfectly aligned regardless
    # of which emoji Discord renders for the tier.
    if show_tier:
        header = (
            f"{'Rank':>{rank_width}}  "
            f"{'Username':<{username_width}}   "
            f"{'GP':>{games_width}}  "
            f"{metric_header:>{metric_width}}  "
            f"Tier"
        )
        separator = (
            f"{'-' * rank_width}  "
            f"{'-' * username_width}   "
            f"{'-' * games_width}  "
            f"{'-' * metric_width}  "
            f"----"
        )
    else:
        header = (
            f"{'Rank':>{rank_width}}  "
            f"{'Username':<{username_width}}   "
            f"{'GP':>{games_width}}  "
            f"{metric_header:>{metric_width}}"
        )
        separator = (
            f"{'-' * rank_width}  "
            f"{'-' * username_width}   "
            f"{'-' * games_width}  "
            f"{'-' * metric_width}"
        )

    lines = [header, separator]

    for rank, (
        entry,
        display_name,
        metric_text,
    ) in enumerate(
        zip(
            page_entries,
            display_names,
            metric_texts,
        ),
        start=start + 1,
    ):
        games_text = f"{entry.games:,}"

        if show_tier:
            tier = get_display_tier(entry, metric)
            lines.append(
                f"{rank:>{rank_width}}  "
                f"{display_name:<{username_width}}   "
                f"{games_text:>{games_width}}  "
                f"{metric_text:>{metric_width}}  "
                f"{tier}"
            )
        else:
            lines.append(
                f"{rank:>{rank_width}}  "
                f"{display_name:<{username_width}}   "
                f"{games_text:>{games_width}}  "
                f"{metric_text:>{metric_width}}"
            )

    return (
        "```\n"
        + "\n".join(lines)
        + "\n```"
    )


DAILY_DESCRIPTION_LIMIT = 4096


def build_daily_table(
    entries: list[LeaderboardEntry],
    metric: str,
) -> tuple[str, int]:
    """
    Build the automatic daily table using the same layout as /leaderboard.

    Tier is kept as the final column because Discord emoji use variable
    visual widths even inside code blocks. Keeping emoji last means the
    numeric/text columns before it remain perfectly aligned.
    """

    if not entries:
        return "No qualifying players.", 0

    rank_width = max(
        len("Rank"),
        len(str(len(entries))),
    )

    display_names = [
        get_display_username(entry, metric)
        for entry in entries
    ]

    username_width = max(
        len("Username"),
        min(
            32,
            max(len(name) for name in display_names),
        ),
    )

    games_texts = [
        f"{entry.games:,}"
        for entry in entries
    ]
    games_header = (
        "Votes" if metric in {"crit_accuracy", "crit_errors"}
        else "Res GP" if metric == "false_merlin_shots"
        else "GP"
    )
    games_width = max(
        len(games_header),
        max(len(value) for value in games_texts),
    )

    if metric == "total_time":
        metric_header = "Time"
        metric_texts = [
            format_play_time(entry.total_time_seconds)
            for entry in entries
        ]
    elif metric == "crit_errors":
        metric_header = "Error %"
        metric_texts = [
            f"{(entry.crit_errors / entry.games * 100):.1f}% ({entry.crit_errors})"
            if entry.games else "N/A"
            for entry in entries
        ]
    elif metric == "false_merlin_shots":
        metric_header = "Shots"
        metric_texts = [
            f"{entry.wins:,} ({entry.win_rate:.1f}%)"
            for entry in entries
        ]
    elif metric == "rating":
        metric_header = "Rating"
        metric_texts = [
            (
                f"{entry.rating:,}"
                if entry.rating is not None
                else "N/A"
            )
            for entry in entries
        ]
    else:
        metric_header = "WR"
        metric_texts = [
            f"{entry.win_rate:.1f}%"
            for entry in entries
        ]

    metric_width = max(
        len(metric_header),
        max(len(value) for value in metric_texts),
    )

    show_tier = leaderboard_shows_tier(metric)

    if show_tier:
        header = (
            f"{'Rank':>{rank_width}}  "
            f"{'Username':<{username_width}}   "
            f"{'GP':>{games_width}}  "
            f"{metric_header:>{metric_width}}  "
            f"Tier"
        )
        separator = (
            f"{'-' * rank_width}  "
            f"{'-' * username_width}   "
            f"{'-' * games_width}  "
            f"{'-' * metric_width}  "
            f"----"
        )
    else:
        header = (
            f"{'Rank':>{rank_width}}  "
            f"{'Username':<{username_width}}   "
            f"{'GP':>{games_width}}  "
            f"{metric_header:>{metric_width}}"
        )
        separator = (
            f"{'-' * rank_width}  "
            f"{'-' * username_width}   "
            f"{'-' * games_width}  "
            f"{'-' * metric_width}"
        )

    lines = [header, separator]
    displayed = 0

    for rank, (
        entry,
        display_name,
        metric_text,
    ) in enumerate(
        zip(
            entries,
            display_names,
            metric_texts,
        ),
        start=1,
    ):
        if len(display_name) > username_width:
            display_name = (
                display_name[: username_width - 1]
                + "…"
            )

        if show_tier:
            tier = get_display_tier(entry, metric)
            row = (
                f"{rank:>{rank_width}}  "
                f"{display_name:<{username_width}}   "
                f"{entry.games:>{games_width},}  "
                f"{metric_text:>{metric_width}}  "
                f"{tier}"
            )
        else:
            row = (
                f"{rank:>{rank_width}}  "
                f"{display_name:<{username_width}}   "
                f"{entry.games:>{games_width},}  "
                f"{metric_text:>{metric_width}}"
            )

        candidate = (
            "```\n"
            + "\n".join(lines + [row])
            + "\n```"
        )

        if len(candidate) > DAILY_DESCRIPTION_LIMIT:
            break

        lines.append(row)
        displayed += 1

    if displayed == 0:
        return "No qualifying players fit in the embed.", 0

    return (
        "```\n"
        + "\n".join(lines)
        + "\n```",
        displayed,
    )


def build_daily_embed(
    *,
    season_name: str,
    entries: list[LeaderboardEntry],
    metric: str,
    minimum_games: int,
) -> discord.Embed:
    display_name = DISPLAY_NAMES[metric]

    description, displayed = build_daily_table(
        entries=entries,
        metric=metric,
    )

    embed = discord.Embed(
        title=(
            f"{season_name} — Live {display_name}"
        ),
        description=description,
        color=discord.Color.blurple(),
    )

    embed.set_footer(
        text=(
            f"Showing {displayed} of "
            f"{len(entries)} qualifying players • "
            f"Minimum games: {minimum_games} • "
            "Updates after every match"
        )
    )

    return embed


class LeaderboardView(discord.ui.View):
    def __init__(
        self,
        *,
        entries: list[LeaderboardEntry],
        season_name: str,
        metric: str,
        minimum_games: int,
        requested_limit: int | None,
        total_qualifying_before_limit: int,
        refreshed_count: int,
        failed_count: int,
        cache_hit: bool,
        cache_age_seconds: int | None,
        requesting_user_id: int,
    ) -> None:
        super().__init__(timeout=180)

        self.entries = entries
        self.season_name = season_name
        self.metric = metric
        self.minimum_games = minimum_games
        self.requested_limit = requested_limit
        self.total_qualifying_before_limit = (
            total_qualifying_before_limit
        )
        self.refreshed_count = refreshed_count
        self.failed_count = failed_count
        self.cache_hit = cache_hit
        self.cache_age_seconds = cache_age_seconds
        self.requesting_user_id = requesting_user_id

        self.page = 0
        self.total_pages = max(
            1,
            math.ceil(len(entries) / PAGE_SIZE),
        )

        self._update_buttons()

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        if interaction.user.id != self.requesting_user_id:
            await interaction.response.send_message(
                (
                    "Only the person who opened this leaderboard "
                    "can change pages."
                ),
                ephemeral=True,
            )
            return False

        return True

    def _update_buttons(self) -> None:
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = (
            self.page >= self.total_pages - 1
        )

    def build_embed(self) -> discord.Embed:
        display_name = DISPLAY_NAMES[self.metric]

        if self.entries:
            start = self.page * PAGE_SIZE + 1
            end = min(
                (self.page + 1) * PAGE_SIZE,
                len(self.entries),
            )
            showing_text = (
                f"Showing {start}–{end} of "
                f"{len(self.entries)} displayed players"
            )
        else:
            showing_text = "No qualifying players"

        embed = discord.Embed(
            title=(
                f"{self.season_name} — {display_name}"
            ),
            description=build_page_description(
                entries=self.entries,
                page=self.page,
                metric=self.metric,
            ),
            color=discord.Color.blurple(),
        )

        footer_parts = [
            showing_text,
            f"Page {self.page + 1}/{self.total_pages}",
            (
                f"Minimum votes: {self.minimum_games}"
                if self.metric in {"crit_accuracy", "crit_errors"}
                else f"Minimum non-Merlin Resistance games: {self.minimum_games}"
                if self.metric == "false_merlin_shots"
                else f"Minimum games: {self.minimum_games}"
            ),
        ]

        if self.requested_limit is not None:
            footer_parts.append(
                f"Top: {self.requested_limit}"
            )

        footer_parts.append(
            (
                "Qualifying before limit: "
                f"{self.total_qualifying_before_limit}"
            )
        )

        if self.cache_hit:
            cache_age = (
                self.cache_age_seconds
                if self.cache_age_seconds is not None
                else 0
            )
            footer_parts.append(
                (
                    f"Cached: {cache_age // 60}m "
                    f"{cache_age % 60}s old"
                )
            )
        else:
            footer_parts.append(
                f"Freshly refreshed: {self.refreshed_count}"
            )

        if self.failed_count:
            footer_parts.append(
                f"Failed: {self.failed_count}"
            )

        embed.set_footer(
            text=" • ".join(footer_parts)
        )

        return embed

    @discord.ui.button(
        label="Previous",
        emoji="◀️",
        style=discord.ButtonStyle.secondary,
    )
    async def previous_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if self.page > 0:
            self.page -= 1

        self._update_buttons()

        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
        )

    @discord.ui.button(
        label="Next",
        emoji="▶️",
        style=discord.ButtonStyle.secondary,
    )
    async def next_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if self.page < self.total_pages - 1:
            self.page += 1

        self._update_buttons()

        await interaction.response.edit_message(
            embed=self.build_embed(),
            view=self,
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True


class LeaderboardCommands(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
    ) -> None:
        self.bot = bot

        # Every Discord server receives a completely independent cache.
        self._cached_profiles: dict[
            int,
            dict[str, PlayerProfile],
        ] = {}
        self._cache_refreshed_at: dict[int, float] = {}
        self._cache_season_id: dict[int, int] = {}
        self._cache_registered_usernames: dict[
            int,
            set[str],
        ] = {}
        self._cache_failed_count: dict[int, int] = {}
        self._refresh_locks: dict[int, asyncio.Lock] = {}
        self._socket_refresh_task: asyncio.Task | None = None
        self._last_socket_refresh_at = 0.0

        self.rating_tracker = ProAvalonRatingTracker(
            bot.proavalon_scraper,
            bot=bot,
        )
        self._rating_tracker_start_task = (
            asyncio.create_task(
                self._start_rating_tracker_when_ready()
            )
        )
        self._profile_sync_loop.start()

    async def _start_rating_tracker_when_ready(
        self,
    ) -> None:
        await self.bot.wait_until_ready()
        self.rating_tracker.start()

    def cog_unload(self) -> None:
        if not self._rating_tracker_start_task.done():
            self._rating_tracker_start_task.cancel()

        asyncio.create_task(
            self.rating_tracker.stop()
        )
        self._profile_sync_loop.cancel()
        if self._socket_refresh_task is not None:
            self._socket_refresh_task.cancel()

    async def refresh_current_season_profiles(
        self,
        guild_id: int,
        *,
        allow_recent_reuse: bool = False,
    ) -> tuple[object | None, list[PlayerProfile], int, int]:
        """Force every registered active-season profile into persistent cache."""
        season = await get_active_season(guild_id)
        if season is None:
            return None, [], 0, 0
        players = await get_registered_players_with_links(
            guild_id, int(season["id"])
        )
        if not players:
            return season, [], 0, 0
        profiles, refreshed, failed, _ = await self.get_leaderboard_profiles(
            guild_id=guild_id,
            season_id=int(season["id"]),
            players=players,
            force_refresh=True,
            allow_recent_force_reuse=allow_recent_reuse,
        )
        # /stats player uses this shared in-memory profile cache. Populate it
        # from the same refresh so that command does not immediately scrape
        # the website again for the same data.
        for profile in profiles:
            self.bot.profile_cache.set(profile.username, profile)
        return season, profiles, refreshed, failed

    async def _refresh_all_current_seasons(self, reason: str) -> None:
        print(f"Refreshing current-season website statistics: {reason}.")
        for guild in self.bot.guilds:
            try:
                season, profiles, refreshed, failed = (
                    await self.refresh_current_season_profiles(guild.id)
                )
                if season is not None:
                    print(
                        f"Website-stat refresh for guild {guild.id}: "
                        f"{refreshed} refreshed, {failed} failed, "
                        f"{len(profiles)} available."
                    )
            except Exception as error:
                print(
                    f"Website-stat refresh failed for guild {guild.id}: "
                    f"{error!r}"
                )

    def notify_proavalon_connected(self) -> None:
        """Start one immediate refresh after a live-socket (re)connection."""
        now = time.monotonic()
        if self._socket_refresh_task is not None and not self._socket_refresh_task.done():
            return
        # A brief socket flap should not enqueue another full roster scrape
        # while the just-completed data is still current.
        if now - self._last_socket_refresh_at < 5 * 60:
            return
        self._last_socket_refresh_at = now
        self._socket_refresh_task = asyncio.create_task(
            self._refresh_all_current_seasons("ProAvalon socket connected"),
            name="proavalon-reconnect-profile-refresh",
        )

    @tasks.loop(hours=6)
    async def _profile_sync_loop(self) -> None:
        """Refresh saved website totals without delaying leaderboard commands."""
        await self._refresh_all_current_seasons("scheduled six-hour refresh")

    @_profile_sync_loop.before_loop
    async def _before_profile_sync_loop(self) -> None:
        await self.bot.wait_until_ready()

    def _get_refresh_lock(
        self,
        guild_id: int,
    ) -> asyncio.Lock:
        lock = self._refresh_locks.get(guild_id)

        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[guild_id] = lock

        return lock

    def _cache_age_seconds(
        self,
        guild_id: int,
    ) -> int | None:
        refreshed_at = self._cache_refreshed_at.get(
            guild_id
        )

        if refreshed_at is None:
            return None

        return max(
            0,
            int(time.monotonic() - refreshed_at),
        )

    def _cache_matches_roster(
        self,
        *,
        guild_id: int,
        season_id: int,
        registered_usernames: set[str],
    ) -> bool:
        return (
            self._cache_season_id.get(guild_id)
            == season_id
            and self._cache_registered_usernames.get(
                guild_id
            )
            == registered_usernames
            and guild_id in self._cached_profiles
        )

    def _cache_is_valid(
        self,
        *,
        guild_id: int,
        season_id: int,
        registered_usernames: set[str],
        max_age_seconds: int,
    ) -> bool:
        if not self._cache_matches_roster(
            guild_id=guild_id,
            season_id=season_id,
            registered_usernames=registered_usernames,
        ):
            return False

        age = self._cache_age_seconds(guild_id)

        if age is None:
            return False

        return age < max_age_seconds

    async def _scrape_registered_profiles(
        self,
        *,
        guild_id: int,
        season_id: int,
        players,
        fallback_profiles: list[PlayerProfile] | None = None,
    ) -> tuple[list[PlayerProfile], int, int]:
        registered_usernames = {
            player["proavalon_username"].casefold()
            for player in players
        }
        persisted_profiles: list[PlayerProfile] = []

        profiles_by_username: dict[str, PlayerProfile] = {
            profile.username.casefold(): profile
            for profile in (fallback_profiles or [])
        }
        refreshed_count = 0
        failed_count = 0

        for player in players:
            username = player["proavalon_username"]

            try:
                profile = (
                    await self.bot.proavalon_scraper
                    .get_profile_data(username)
                )

            except (
                ProAvalonUserNotFound,
                ProAvalonLoginError,
                ProAvalonError,
                asyncio.TimeoutError,
                ValueError,
            ):
                failed_count += 1
                continue

            profiles_by_username[
                profile.username.casefold()
            ] = profile
            refreshed_count += 1
            await save_profile_snapshot(profile)

        self._cached_profiles[guild_id] = (
            profiles_by_username
        )
        self._cache_refreshed_at[guild_id] = (
            time.monotonic()
        )
        self._cache_season_id[guild_id] = season_id
        self._cache_registered_usernames[guild_id] = (
            registered_usernames
        )
        self._cache_failed_count[guild_id] = (
            failed_count
        )

        return (
            list(profiles_by_username.values()),
            refreshed_count,
            failed_count,
        )

    async def get_leaderboard_profiles(
        self,
        *,
        guild_id: int,
        season_id: int,
        players,
        force_refresh: bool = False,
        allow_recent_force_reuse: bool = False,
    ) -> tuple[list[PlayerProfile], int, int, bool]:
        """
        Return the shared guild leaderboard snapshot.

        Normal commands use memory first and then persistent database
        snapshots. Only an explicit or scheduled refresh scrapes a complete
        roster once snapshots have been established.
        """

        registered_usernames = {
            player["proavalon_username"].casefold()
            for player in players
        }

        if not force_refresh:
            if self._cache_is_valid(
                guild_id=guild_id,
                season_id=season_id,
                registered_usernames=registered_usernames,
                max_age_seconds=LEADERBOARD_CACHE_SECONDS,
            ):
                return (
                    list(self._cached_profiles[guild_id].values()),
                    0,
                    self._cache_failed_count.get(guild_id, 0),
                    True,
                )

        # Normal commands are database-first after the small in-memory check.
        # Persistent snapshots survive
        # Railway restarts and avoid scraping every ProAvalon profile merely
        # because somebody opened a leaderboard. Explicit/admin and scheduled
        # refreshes still take the live scraping path below.
        if not force_refresh:
            persisted_profiles, persisted_age = await load_profile_snapshots(
                registered_usernames
            )
            persisted_by_username = {
                profile.username.casefold(): profile
                for profile in persisted_profiles
            }
            if persisted_by_username:
                self._cached_profiles[guild_id] = persisted_by_username
                self._cache_refreshed_at[guild_id] = time.monotonic() - float(
                    persisted_age or 0
                )
                self._cache_season_id[guild_id] = season_id
                self._cache_registered_usernames[guild_id] = registered_usernames
                self._cache_failed_count[guild_id] = len(
                    registered_usernames.difference(persisted_by_username)
                )
                return (
                    list(persisted_by_username.values()),
                    0,
                    self._cache_failed_count[guild_id],
                    True,
                )
            else:
                # No website I/O is allowed on the command path. The
                # background sync or /leaderboard-refresh will populate it.
                return [], 0, len(registered_usernames), True

        elif allow_recent_force_reuse:
            if self._cache_is_valid(
                guild_id=guild_id,
                season_id=season_id,
                registered_usernames=registered_usernames,
                max_age_seconds=DAILY_REFRESH_GRACE_SECONDS,
            ):
                return (
                    list(
                        self._cached_profiles[
                            guild_id
                        ].values()
                    ),
                    0,
                    self._cache_failed_count.get(
                        guild_id,
                        0,
                    ),
                    True,
                )

        if force_refresh:
            persisted_profiles, _ = await load_profile_snapshots(
                registered_usernames
            )

        async with self._get_refresh_lock(guild_id):
            # Recheck after waiting. Another request may already have
            # completed the refresh while we were queued.
            if not force_refresh:
                if self._cache_is_valid(
                    guild_id=guild_id,
                    season_id=season_id,
                    registered_usernames=registered_usernames,
                    max_age_seconds=LEADERBOARD_CACHE_SECONDS,
                ):
                    return (
                        list(
                            self._cached_profiles[
                                guild_id
                            ].values()
                        ),
                        0,
                        self._cache_failed_count.get(
                            guild_id,
                            0,
                        ),
                        True,
                    )

            elif allow_recent_force_reuse:
                if self._cache_is_valid(
                    guild_id=guild_id,
                    season_id=season_id,
                    registered_usernames=registered_usernames,
                    max_age_seconds=DAILY_REFRESH_GRACE_SECONDS,
                ):
                    return (
                        list(
                            self._cached_profiles[
                                guild_id
                            ].values()
                        ),
                        0,
                        self._cache_failed_count.get(
                            guild_id,
                            0,
                        ),
                        True,
                    )

            profiles, refreshed, failed = (
                await self._scrape_registered_profiles(
                    guild_id=guild_id,
                    season_id=season_id,
                    players=players,
                    fallback_profiles=persisted_profiles,
                )
            )

            return (
                profiles,
                refreshed,
                failed,
                False,
            )

    def build_entries(
        self,
        *,
        profiles: list[PlayerProfile],
        tracked_player_count: int,
        metric: str,
        minimum_games: int,
    ) -> list[LeaderboardEntry]:
        game_size_key = f"{tracked_player_count}p"

        entries = [
            build_leaderboard_entry(
                profile=profile,
                game_size_key=game_size_key,
                metric=metric,
            )
            for profile in profiles
        ]

        entries = [
            entry
            for entry in entries
            if entry.games >= minimum_games
        ]

        return sort_entries(
            entries,
            metric=metric,
        )

    @app_commands.command(
        name="leaderboard",
        description="Shows this server's active-season leaderboard.",
    )
    @app_commands.describe(
        statistic="Role, alignment, overall, or rating leaderboard.",
        players_shown=(
            "Optional maximum number of players to display."
        ),
        minimum_games=(
            "Optional minimum games required to qualify. "
            f"Defaults to {DEFAULT_MINIMUM_GAMES}."
        ),
    )
    @app_commands.choices(
        statistic=LEADERBOARD_CHOICES,
    )
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        statistic: app_commands.Choice[str],
        players_shown: app_commands.Range[int, 1, 500] | None = None,
        minimum_games: app_commands.Range[int, 0, 999]
        = DEFAULT_MINIMUM_GAMES,
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        guild_id = interaction.guild_id
        season = await get_active_season(guild_id)

        if season is None:
            await interaction.response.send_message(
                "No community season is currently active in this server.",
                ephemeral=True,
            )
            return

        players = await get_registered_players_with_links(
            guild_id,
            int(season["id"]),
        )

        if not players:
            await interaction.response.send_message(
                (
                    f"No players are registered for "
                    f"{season_display_name(season)} "
                    "in this server."
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(
            thinking=True,
        )

        effective_minimum = minimum_games
        if statistic.value in {"crit_accuracy", "crit_errors"} and minimum_games == DEFAULT_MINIMUM_GAMES:
            effective_minimum = 15

        if statistic.value == "false_merlin_shots":
            assassination_stats = await get_season_merlin_shot_stats(
                int(season["id"])
            )
            registered = {
                str(row["proavalon_username"]).casefold()
                for row in players
            }
            entries = [
                LeaderboardEntry(
                    username=item.username,
                    games=item.non_merlin_games,
                    wins=item.false_merlin_shots,
                    losses=(
                        item.non_merlin_games - item.false_merlin_shots
                    ),
                )
                for key, item in assassination_stats.items()
                if key in registered
                and item.non_merlin_games >= effective_minimum
            ]
            entries = sort_entries(entries, statistic.value)
            total_qualifying_before_limit = len(entries)
            displayed_entries = (
                entries if players_shown is None else entries[:players_shown]
            )
            view = LeaderboardView(
                entries=displayed_entries,
                season_name=season_display_name(season),
                metric=statistic.value,
                minimum_games=effective_minimum,
                requested_limit=players_shown,
                total_qualifying_before_limit=total_qualifying_before_limit,
                refreshed_count=0,
                failed_count=0,
                cache_hit=True,
                cache_age_seconds=0,
                requesting_user_id=interaction.user.id,
            )
            await interaction.followup.send(embed=view.build_embed(), view=view)
            return

        if statistic.value in {"crit_accuracy", "crit_errors"}:
            voting = await get_season_voting_metrics(int(season["id"]))
            entries = []
            registered = {
                str(row["proavalon_username"]).casefold()
                for row in players
            }
            for key, item in voting.items():
                if key not in registered or item.overall.eligible_votes < effective_minimum:
                    continue
                entries.append(
                    LeaderboardEntry(
                        username=item.username,
                        games=item.overall.eligible_votes,
                        wins=item.overall.correct_votes,
                        losses=item.overall.eligible_votes - item.overall.correct_votes,
                        crit_errors=item.overall.crit_errors,
                    )
                )
            entries = sort_entries(entries, statistic.value)
            total_qualifying_before_limit = len(entries)
            displayed_entries = entries if players_shown is None else entries[:players_shown]
            view = LeaderboardView(
                entries=displayed_entries,
                season_name=season_display_name(season),
                metric=statistic.value,
                minimum_games=effective_minimum,
                requested_limit=players_shown,
                total_qualifying_before_limit=total_qualifying_before_limit,
                refreshed_count=0,
                failed_count=0,
                cache_hit=True,
                cache_age_seconds=0,
                requesting_user_id=interaction.user.id,
            )
            await interaction.followup.send(embed=view.build_embed(), view=view)
            return

        (
            profiles,
            refreshed_count,
            failed_count,
            cache_hit,
        ) = await self.get_leaderboard_profiles(
            guild_id=guild_id,
            season_id=int(season["id"]),
            players=players,
        )
        entries = self.build_entries(
            profiles=profiles,
            tracked_player_count=int(season["tracked_player_count"]),
            metric=statistic.value,
            minimum_games=minimum_games,
        )

        total_qualifying_before_limit = len(entries)

        if players_shown is None:
            displayed_entries = entries
        else:
            displayed_entries = entries[
                :players_shown
            ]

        view = LeaderboardView(
            entries=displayed_entries,
            season_name=season_display_name(season),
            metric=statistic.value,
            minimum_games=minimum_games,
            requested_limit=players_shown,
            total_qualifying_before_limit=(
                total_qualifying_before_limit
            ),
            refreshed_count=refreshed_count,
            failed_count=failed_count,
            cache_hit=cache_hit,
            cache_age_seconds=self._cache_age_seconds(guild_id),
            requesting_user_id=interaction.user.id,
        )

        await interaction.followup.send(
            embed=view.build_embed(),
            view=view,
        )

    @app_commands.command(
        name="leaderboard-refresh",
        description="Refreshes every registered player's website statistics.",
    )
    @bot_admin_only()
    async def leaderboard_refresh(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        guild_id = interaction.guild_id
        season = await get_active_season(guild_id)

        if season is None:
            await interaction.response.send_message(
                "No community season is currently active in this server.",
                ephemeral=True,
            )
            return

        players = await get_registered_players_with_links(
            guild_id,
            int(season["id"]),
        )

        if not players:
            await interaction.response.send_message(
                "No registered players are available to refresh.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        _, profiles, refreshed, failed = await self.refresh_current_season_profiles(
            guild_id,
            allow_recent_reuse=False,
        )
        await interaction.followup.send(
            (
                f"Website statistics refreshed for "
                f"{season_display_name(season)}.\n"
                f"Successfully refreshed: **{refreshed:,}**\n"
                f"Failed live requests: **{failed:,}**\n"
                f"Profiles available (including saved fallbacks): **{len(profiles):,}**"
            ),
            ephemeral=True,
        )

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, app_commands.CheckFailure):
            message = (
                "You do not have bot administrator permission "
                "for this server."
            )

            if interaction.response.is_done():
                await interaction.followup.send(
                    message,
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    message,
                    ephemeral=True,
                )
            return

        raise error


async def timezone_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    normalized = current.strip().casefold()

    matches = [
        timezone_name
        for timezone_name in COMMON_TIMEZONES
        if normalized in timezone_name.casefold()
    ]

    return [
        app_commands.Choice(
            name=timezone_name,
            value=timezone_name,
        )
        for timezone_name in matches[:25]
    ]


class ServerConfigCommands(
    commands.GroupCog,
    group_name="server",
    group_description="Configure this server's ProAvalon bot settings.",
):
    def __init__(
        self,
        bot: commands.Bot,
    ) -> None:
        self.bot = bot

    @app_commands.command(
        name="timezone",
        description="Sets or displays this server's timezone.",
    )
    @app_commands.describe(
        timezone=(
            "IANA timezone, e.g. America/New_York. "
            "Leave blank to view the current timezone."
        ),
    )
    @app_commands.autocomplete(
        timezone=timezone_autocomplete,
    )
    @bot_admin_only()
    async def timezone(
        self,
        interaction: discord.Interaction,
        timezone: str | None = None,
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        if timezone is None:
            current = await get_guild_timezone(
                interaction.guild_id
            )

            if current is None:
                await interaction.response.send_message(
                    (
                        "No timezone is configured for this server.\n"
                        "Example: `/server timezone "
                        "timezone:America/New_York`"
                    ),
                    ephemeral=True,
                )
                return

            await interaction.response.send_message(
                f"Server timezone: `{current}`",
                ephemeral=True,
            )
            return

        clean_timezone = timezone.strip()

        try:
            ZoneInfo(clean_timezone)
        except ZoneInfoNotFoundError:
            await interaction.response.send_message(
                (
                    f"`{clean_timezone}` is not a valid installed "
                    "IANA timezone.\n"
                    "Example: `America/New_York`"
                ),
                ephemeral=True,
            )
            return

        await set_guild_timezone(
            interaction.guild_id,
            clean_timezone,
        )

        await interaction.response.send_message(
            (
                f"Server timezone set to "
                f"`{clean_timezone}`."
            ),
            ephemeral=True,
        )


class DailyLeaderboardCommands(
    commands.GroupCog,
    group_name="daily-leaderboard",
    group_description="Configure a live auto-updating leaderboard.",
):
    def __init__(
        self,
        bot: commands.Bot,
    ) -> None:
        self.bot = bot
        self._live_refresh_tasks: dict[int, asyncio.Task] = {}
        self.live_reconcile_loop.start()

    def cog_unload(self) -> None:
        self.live_reconcile_loop.cancel()
        for task in self._live_refresh_tasks.values():
            task.cancel()

    def _leaderboard_cog(
        self,
    ) -> LeaderboardCommands | None:
        cog = self.bot.get_cog(
            "LeaderboardCommands"
        )

        if isinstance(cog, LeaderboardCommands):
            return cog

        return None

    @app_commands.command(
        name="set",
        description="Adds or updates a live leaderboard for a channel.",
    )
    @app_commands.describe(
        leaderboard_type="Leaderboard statistic to keep updated.",
        channel="Channel containing the persistent leaderboard message.",
        minimum_games=(
            "Minimum games in that statistic required to qualify. "
            f"Defaults to {DEFAULT_LIVE_MINIMUM_GAMES}."
        ),
    )
    @app_commands.choices(
        leaderboard_type=DAILY_LEADERBOARD_CHOICES,
    )
    @bot_admin_only()
    async def set_daily(
        self,
        interaction: discord.Interaction,
        leaderboard_type: app_commands.Choice[str],
        channel: discord.TextChannel,
        minimum_games: app_commands.Range[int, 0, 999]
        = DEFAULT_LIVE_MINIMUM_GAMES,
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        config_id = await set_daily_leaderboard_config(
            guild_id=interaction.guild_id,
            leaderboard_type=leaderboard_type.value,
            channel_id=channel.id,
            post_time="live",
            minimum_games=minimum_games,
            # Retained for backward-compatible database storage.
            # Daily rendering now automatically uses the maximum number
            # of rows that fit in one embed instead of a fixed top count.
            top_count=500,
        )

        configs = await get_daily_leaderboard_configs(interaction.guild_id)
        config = next(
            (item for item in configs if int(item["id"]) == config_id),
            None,
        )
        if config is not None:
            await self._refresh_live_for_config(config)

        await interaction.followup.send(
            (
                f"Live **{DISPLAY_NAMES[leaderboard_type.value]}** "
                f"leaderboard enabled in {channel.mention}.\n"
                "Its persistent message will update after every match.\n"
                f"Minimum games: **{minimum_games}**.\n"
                "The live message will show the maximum number of "
                "players that fit in one Discord embed.\n"
                "Other configured live leaderboard channels remain enabled."
            ),
            ephemeral=True,
        )

    @app_commands.command(
        name="info",
        description="Shows all live leaderboard settings in this server.",
    )
    async def info(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        configs = await get_daily_leaderboard_configs(
            interaction.guild_id
        )
        enabled_configs = [
            config
            for config in configs
            if bool(config["enabled"])
        ]

        if not enabled_configs:
            await interaction.response.send_message(
                "No live leaderboards are currently enabled in this server.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="Live Leaderboards",
            description=(
                f"**{len(enabled_configs)} enabled configuration(s)**"
            ),
            color=discord.Color.blurple(),
        )

        for config in enabled_configs:
            embed.add_field(
                name=DISPLAY_NAMES[
                    str(config["leaderboard_type"])
                ],
                value=(
                    f"**Channel:** <#{config['channel_id']}>\n"
                    "**Updates:** After every archived match\n"
                    f"**Minimum games:** {config['minimum_games']}\n"
                    "**Players shown:** Maximum that fits in one embed"
                ),
                inline=False,
            )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
        )

    @app_commands.command(
        name="disable",
        description="Disables one channel's live leaderboard or all of them.",
    )
    @app_commands.describe(
        channel=(
            "Live leaderboard channel to disable. "
            "Leave blank to disable all live leaderboards."
        ),
    )
    @bot_admin_only()
    async def disable(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        disabled_count = await disable_daily_leaderboard(
            interaction.guild_id,
            channel.id if channel is not None else None,
        )

        if disabled_count == 0:
            await interaction.response.send_message(
                (
                    "That channel does not have an enabled live leaderboard."
                    if channel is not None
                    else "All live leaderboards are already disabled."
                ),
                ephemeral=True,
            )
            return

        if channel is not None:
            message = (
                f"The live leaderboard in {channel.mention} has been disabled."
            )
        else:
            message = (
                f"Disabled **{disabled_count}** live leaderboard"
                f"{'s' if disabled_count != 1 else ''} in this server."
            )

        await interaction.response.send_message(
            message,
            ephemeral=True,
        )

    def schedule_live_refresh(self, guild_id: int) -> None:
        """Debounce match completions into one leaderboard message edit."""
        existing = self._live_refresh_tasks.get(int(guild_id))
        if existing is not None and not existing.done():
            return

        async def delayed_refresh() -> None:
            try:
                # Let the match transaction and live rating update settle.
                await asyncio.sleep(2)
                await self.refresh_live_for_guild(int(guild_id))
            except Exception as error:
                print(
                    f"Live leaderboard refresh failed for guild {guild_id}: "
                    f"{error!r}"
                )
            finally:
                self._live_refresh_tasks.pop(int(guild_id), None)

        self._live_refresh_tasks[int(guild_id)] = asyncio.create_task(
            delayed_refresh(),
            name=f"live-leaderboard-{guild_id}",
        )

    async def refresh_live_for_guild(self, guild_id: int) -> None:
        configs = await get_enabled_daily_leaderboards()
        for config in configs:
            if int(config["guild_id"]) != int(guild_id):
                continue
            await self._refresh_live_for_config(config)

    async def _rating_entries_from_matches(
        self,
        *,
        season_id: int,
        players,
        profiles: list[PlayerProfile],
        tracked_player_count: int,
        minimum_games: int,
    ) -> list[LeaderboardEntry]:
        registered = {
            str(row["proavalon_username"]).casefold():
                str(row["proavalon_username"])
            for row in players
        }
        records: dict[str, list[int]] = {
            key: [0, 0]
            for key in registered
        }
        for match in await get_season_matches(season_id):
            winner = str(match.winner or "").casefold()
            winner_alignment = (
                "Resistance" if "res" in winner
                else "Spy" if "spy" in winner
                else None
            )
            for participant in match.participants:
                key = participant.username.casefold()
                if key not in records:
                    continue
                records[key][0] += 1
                if (
                    winner_alignment is not None
                    and participant.alignment == winner_alignment
                ):
                    records[key][1] += 1

        # Stored website snapshots include games that occurred while Pbot's
        # match tracker was offline. Archived matches, meanwhile, include the
        # newest game immediately. Prefer whichever stored source has the
        # larger count so the live board never regresses or waits on scraping.
        snapshot_entries = {
            entry.username.casefold(): entry
            for entry in (
                build_leaderboard_entry(
                    profile=profile,
                    game_size_key=f"{tracked_player_count}p",
                    metric="rating",
                )
                for profile in profiles
            )
        }

        entries: list[LeaderboardEntry] = []
        for key, (archived_games, archived_wins) in records.items():
            stored = snapshot_entries.get(key)
            if stored is not None and stored.games >= archived_games:
                games = stored.games
                wins = stored.wins
                losses = stored.losses
            else:
                games = archived_games
                wins = archived_wins
                losses = archived_games - archived_wins
            if games < minimum_games:
                continue
            rating = get_cached_rating(registered[key])
            entries.append(
                LeaderboardEntry(
                    username=(rating.username if rating else registered[key]),
                    games=games,
                    wins=wins,
                    losses=losses,
                    rating_bracket=(rating.rating_bracket if rating else None),
                    rating=(rating.rating if rating else None),
                    rating_updated_at=(rating.rating_updated_at if rating else None),
                )
            )
        return sort_entries(entries, "rating")

    async def _refresh_live_for_config(self, config) -> None:
        leaderboard_cog = self._leaderboard_cog()

        if leaderboard_cog is None:
            return

        guild_id = int(config["guild_id"])
        season = await get_active_season(
            guild_id
        )

        if season is None:
            return

        players = await get_registered_players_with_links(
            guild_id,
            int(season["id"]),
        )

        if not players:
            return

        metric = str(config["leaderboard_type"])
        minimum_games = int(
            config["minimum_games"]
        )
        if metric == "rating":
            profiles, _, _, _ = await leaderboard_cog.get_leaderboard_profiles(
                guild_id=guild_id,
                season_id=int(season["id"]),
                players=players,
            )
            entries = await self._rating_entries_from_matches(
                season_id=int(season["id"]),
                players=players,
                profiles=profiles,
                tracked_player_count=int(season["tracked_player_count"]),
                minimum_games=minimum_games,
            )
        elif metric in {"crit_accuracy", "crit_errors"}:
            voting = await get_season_voting_metrics(int(season["id"]))
            registered = {
                str(row["proavalon_username"]).casefold()
                for row in players
            }
            entries = [
                LeaderboardEntry(
                    username=item.username,
                    games=item.overall.eligible_votes,
                    wins=item.overall.correct_votes,
                    losses=(
                        item.overall.eligible_votes
                        - item.overall.correct_votes
                    ),
                    crit_errors=item.overall.crit_errors,
                )
                for key, item in voting.items()
                if key in registered
                and item.overall.eligible_votes >= minimum_games
            ]
            entries = sort_entries(entries, metric)
        else:
            profiles, _, _, _ = await leaderboard_cog.get_leaderboard_profiles(
                guild_id=guild_id,
                season_id=int(season["id"]),
                players=players,
            )
            entries = leaderboard_cog.build_entries(
                profiles=profiles,
                tracked_player_count=int(season["tracked_player_count"]),
                metric=metric,
                minimum_games=minimum_games,
            )

        embed = build_daily_embed(
            season_name=season_display_name(season),
            entries=entries,
            metric=metric,
            minimum_games=minimum_games,
        )

        channel_id = int(config["channel_id"])

        channel = self.bot.get_channel(
            channel_id
        )

        if channel is None:
            try:
                channel = await self.bot.fetch_channel(
                    channel_id
                )
            except discord.DiscordException as error:
                print(
                    (
                        "Could not fetch live leaderboard "
                        f"channel {channel_id}: {error}"
                    )
                )
                return

        if not isinstance(
            channel,
            (
                discord.TextChannel,
                discord.Thread,
            ),
        ):
            return

        try:
            message = None
            message_id = config["live_message_id"]
            if message_id:
                try:
                    message = await channel.fetch_message(int(message_id))
                except discord.NotFound:
                    message = None
            if message is None:
                message = await channel.send(embed=embed)
                await set_live_leaderboard_message(
                    int(config["id"]), message.id
                )
            else:
                await message.edit(embed=embed)
        except discord.DiscordException as error:
            print(
                (
                    "Could not update live leaderboard "
                    f"for guild {guild_id}: {error}"
                )
            )
            return

    @tasks.loop(minutes=10)
    async def live_reconcile_loop(self) -> None:
        """Recovery refresh if a match event or Discord edit was missed."""
        for config in await get_enabled_daily_leaderboards():
            try:
                await self._refresh_live_for_config(config)
            except Exception as error:
                print(
                    "Live leaderboard reconciliation error:",
                    repr(error),
                )

    @live_reconcile_loop.before_loop
    async def before_live_reconcile_loop(
        self,
    ) -> None:
        await self.bot.wait_until_ready()

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, app_commands.CheckFailure):
            message = (
                "You do not have bot administrator permission "
                "for this server."
            )

            if interaction.response.is_done():
                await interaction.followup.send(
                    message,
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    message,
                    ephemeral=True,
                )
            return

        raise error


async def setup(
    bot: commands.Bot,
) -> None:
    await bot.add_cog(
        LeaderboardCommands(bot)
    )
    await bot.add_cog(
        ServerConfigCommands(bot)
    )
    await bot.add_cog(
        DailyLeaderboardCommands(bot)
    )
