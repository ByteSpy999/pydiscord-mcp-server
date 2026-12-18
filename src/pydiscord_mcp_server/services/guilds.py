from typing import Any

import discord

from ..models import GuildInfo, GuildPage
from ..models.management import GuildUpdate, MutationResult
from .access import DiscordAccess
from .serialization import guild_info

VERIFICATION = {
    "none": discord.VerificationLevel.none,
    "low": discord.VerificationLevel.low,
    "medium": discord.VerificationLevel.medium,
    "high": discord.VerificationLevel.high,
    "highest": discord.VerificationLevel.highest,
}
NOTIFICATIONS = {
    "all_messages": discord.NotificationLevel.all_messages,
    "only_mentions": discord.NotificationLevel.only_mentions,
}
CONTENT_FILTER = {
    "disabled": discord.ContentFilter.disabled,
    "members_without_roles": discord.ContentFilter.no_role,
    "all_members": discord.ContentFilter.all_members,
}


async def list_guilds(access: DiscordAccess, limit: int, after: str | None) -> GuildPage:
    guilds = sorted(access.client.guilds, key=lambda g: g.id)
    allowed = access.settings.discord_allowed_guild_ids
    guilds = [
        g
        for g in guilds
        if (allowed is None or str(g.id) in allowed) and (after is None or g.id > int(after))
    ]
    page = guilds[:limit]
    return GuildPage(
        items=[guild_info(g) for g in page],
        next_cursor=str(page[-1].id) if len(guilds) > limit else None,
    )


async def get_guild_info(access: DiscordAccess, guild_id: str | None) -> GuildInfo:
    return guild_info(await access.guild(guild_id))


async def edit_guild(
    access: DiscordAccess, changes: GuildUpdate, guild_id: str | None, reason: str | None
) -> MutationResult:
    guild = await access.guild(guild_id)
    payload = changes.model_dump(exclude_none=True)
    if not payload:
        raise ValueError("Provide at least one setting to change.")
    kwargs: dict[str, Any] = {"reason": reason}
    if "name" in payload:
        kwargs["name"] = payload["name"]
    if "verification_level" in payload:
        kwargs["verification_level"] = VERIFICATION[payload["verification_level"]]
    if "default_notifications" in payload:
        kwargs["default_notifications"] = NOTIFICATIONS[payload["default_notifications"]]
    if "explicit_content_filter" in payload:
        kwargs["explicit_content_filter"] = CONTENT_FILTER[payload["explicit_content_filter"]]
    if "afk_timeout" in payload:
        kwargs["afk_timeout"] = payload["afk_timeout"]
    if "afk_channel_id" in payload:
        resolved = await access.channel(payload["afk_channel_id"])
        if not isinstance(resolved, discord.VoiceChannel):
            raise ValueError("afk_channel_id must be a voice channel.")
        kwargs["afk_channel"] = resolved
    if "system_channel_id" in payload:
        resolved_system = await access.channel(payload["system_channel_id"])
        if not isinstance(resolved_system, discord.TextChannel):
            raise ValueError("system_channel_id must be a text channel.")
        kwargs["system_channel"] = resolved_system
    if "preferred_locale" in payload:
        kwargs["preferred_locale"] = discord.Locale(payload["preferred_locale"])
    if "description" in payload:
        kwargs["description"] = payload["description"]
    await guild.edit(**kwargs)
    return MutationResult(resource_id=str(guild.id), guild_id=str(guild.id), action="edited")
