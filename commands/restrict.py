import re

import discord
from discord.ext import commands

from database import db
from functions import (
    add_restricted_channels_to_cache,
    ensure_ping_tables,
    get_restricted_channel_ids,
    has_allowed_support_role,
    remove_restricted_channels_from_cache,
)

CHANNEL_TOKEN_RE = re.compile(r"<#(\d+)>")


def parse_channel_ids(ctx: commands.Context, args: str, *, require_exist: bool = True):
    found = []
    seen = set()
    invalid = []

    def add_id(channel_id: int):
        if channel_id in seen:
            return
        seen.add(channel_id)
        channel = ctx.guild.get_channel(channel_id)
        if require_exist and (
            channel is None or not isinstance(channel, discord.abc.GuildChannel)
        ):
            invalid.append(str(channel_id))
            return
        found.append(channel_id)

    for channel in ctx.message.channel_mentions:
        add_id(channel.id)

    for token in re.split(r"[\s,]+", args or ""):
        if not token:
            continue
        mention = CHANNEL_TOKEN_RE.fullmatch(token)
        if mention:
            add_id(int(mention.group(1)))
            continue
        if token.isdigit():
            add_id(int(token))
            continue
        if token.startswith("#"):
            name = token[1:].strip()
            channel = discord.utils.get(ctx.guild.channels, name=name)
            if channel is None:
                invalid.append(token)
            else:
                add_id(channel.id)
            continue
        invalid.append(token)

    return found, invalid


def format_restricted_channels(guild: discord.Guild, channel_ids):
    if not channel_ids:
        return "No restricted channels in this server."
    lines = []
    for channel_id in channel_ids:
        channel = guild.get_channel(channel_id)
        if channel is not None:
            lines.append(f"{channel.mention} (`{channel_id}`)")
        else:
            lines.append(f"Unknown channel (`{channel_id}`)")
    return "\n".join(lines)


class RestrictCommands(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        await ensure_ping_tables(db)

    async def _check_access(self, ctx: commands.Context) -> bool:
        if has_allowed_support_role(ctx.author):
            return True
        await ctx.send(
            "❌ You need administrator permissions or an allowed role to use this command."
        )
        return False

    @commands.group(name="restrict", invoke_without_command=True)
    @commands.guild_only()
    async def restrict(self, ctx: commands.Context, *, args: str = ""):
        if not await self._check_access(ctx):
            return

        if not (args or "").strip():
            channel_ids = get_restricted_channel_ids(ctx.guild.id)
            await ctx.send(
                f"**Restricted channels**\n{format_restricted_channels(ctx.guild, channel_ids)}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        channel_ids, invalid = parse_channel_ids(ctx, args)
        if invalid:
            await ctx.send(f"❌ Not valid channels in this server: {', '.join(invalid)}")
            return
        if not channel_ids:
            await ctx.send("❌ Use: `m!restrict #channel1, #channel2` or channel IDs.")
            return

        already = set(get_restricted_channel_ids(ctx.guild.id))
        to_add = [channel_id for channel_id in channel_ids if channel_id not in already]
        if not to_add:
            await ctx.send("ℹ️ Those channels are already restricted.")
            return

        await db.execute(
            """
            INSERT INTO restricted_channels (serverid, channelid)
            SELECT $1, UNNEST($2::bigint[])
            ON CONFLICT (serverid, channelid) DO NOTHING
            """,
            ctx.guild.id,
            to_add,
        )
        add_restricted_channels_to_cache(ctx.guild.id, to_add)
        listed = ", ".join(f"<#{channel_id}>" for channel_id in to_add)
        await ctx.send(
            f"✅ Restricted naming in: {listed}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @restrict.command(name="remove")
    @commands.guild_only()
    async def remove(self, ctx: commands.Context, *, args: str = ""):
        if not await self._check_access(ctx):
            return

        channel_ids, invalid = parse_channel_ids(ctx, args, require_exist=False)
        if invalid:
            await ctx.send(f"❌ Not valid channels: {', '.join(invalid)}")
            return
        if not channel_ids:
            await ctx.send("❌ Use: `m!restrict remove #channel1` or channel IDs.")
            return

        current = set(get_restricted_channel_ids(ctx.guild.id))
        to_remove = [channel_id for channel_id in channel_ids if channel_id in current]
        missing = [channel_id for channel_id in channel_ids if channel_id not in current]
        if not to_remove:
            await ctx.send("ℹ️ None of those channels are restricted.")
            return

        await db.execute(
            """
            DELETE FROM restricted_channels
            WHERE serverid = $1 AND channelid = ANY($2::bigint[])
            """,
            ctx.guild.id,
            to_remove,
        )
        remove_restricted_channels_from_cache(ctx.guild.id, to_remove)
        listed = ", ".join(f"<#{channel_id}>" for channel_id in to_remove)
        response = f"✅ Removed restrict from: {listed}"
        if missing:
            response += (
                "\nℹ️ Not restricted: "
                + ", ".join(f"<#{channel_id}>" for channel_id in missing)
            )
        await ctx.send(response, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(RestrictCommands(bot))
