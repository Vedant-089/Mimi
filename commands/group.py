import re

import discord
from discord.ext import commands

from database import db
from functions import (
    ensure_ping_tables,
    has_allowed_support_role,
    has_server_permission,
    refresh_reserve_cache,
)

MAX_GROUP_SERVERS = 5
MAX_GROUP_NAME = 64
GROUPS_PER_PAGE = 5


def parse_create_args(args: str):
    text = (args or "").strip()
    if not text:
        return None, []

    if text.startswith('"'):
        end = text.find('"', 1)
        if end == -1:
            return None, []
        name = text[1:end].strip()
        rest = text[end + 1 :].strip()
    else:
        name, _, rest = text.partition(" ")
        name = name.strip()

    server_ids = []
    seen = set()
    for value in re.split(r"[\s,]+", rest):
        if not value:
            continue
        if not value.isdigit():
            return name or None, None
        server_id = int(value)
        if server_id not in seen:
            seen.add(server_id)
            server_ids.append(server_id)
    return name or None, server_ids


async def fetch_guild_member(guild: discord.Guild, user_id: int):
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except (discord.NotFound, discord.HTTPException, discord.Forbidden):
        return None


def format_guild_line(bot: commands.Bot, server_id: int) -> str:
    guild = bot.get_guild(server_id)
    name = guild.name if guild is not None else "Unknown server"
    return f"**{name}**\n`{server_id}`"


async def load_server_groups(server_id: int):
    rows = await db.fetch(
        """
        SELECT group_id, group_name, server_ids
        FROM server_groups
        WHERE $1 = ANY(server_ids)
        ORDER BY lower(group_name)
        """,
        server_id,
    )
    active_id = await db.fetchval(
        "SELECT group_id FROM server_group_active WHERE serverid = $1",
        server_id,
    )
    groups = [
        {
            "id": row["group_id"],
            "name": row["group_name"],
            "server_ids": list(row["server_ids"] or []),
        }
        for row in rows
    ]
    return groups, active_id


async def set_active_group(server_id: int, group_id: int):
    await db.execute(
        """
        INSERT INTO server_group_active (serverid, group_id)
        VALUES ($1, $2)
        ON CONFLICT (serverid) DO UPDATE
        SET group_id = EXCLUDED.group_id
        """,
        server_id,
        group_id,
    )


async def activate_group_if_unset(server_ids, group_id: int):
    for server_id in server_ids:
        await db.execute(
            """
            INSERT INTO server_group_active (serverid, group_id)
            VALUES ($1, $2)
            ON CONFLICT (serverid) DO NOTHING
            """,
            server_id,
            group_id,
        )


class GroupListView(discord.ui.LayoutView):
    def __init__(self, bot, author_id: int, server_id: int, groups, active_id, page: int = 0):
        super().__init__(timeout=180)
        self.bot = bot
        self.author_id = author_id
        self.server_id = server_id
        self.groups = groups
        self.active_id = active_id
        self.page = page
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        total = len(self.groups)
        max_page = max(0, (total - 1) // GROUPS_PER_PAGE) if total else 0
        self.page = min(self.page, max_page)
        start = self.page * GROUPS_PER_PAGE
        page_groups = self.groups[start : start + GROUPS_PER_PAGE]

        children = [
            discord.ui.TextDisplay(
                "# Server Groups\n"
                "A server can be in more than one group. Only one group can be active here."
            ),
            discord.ui.Separator(),
        ]
        if not page_groups:
            children.append(
                discord.ui.TextDisplay(
                    "This server is not in any group.\n"
                    "Use `m!group create <name> serverid1, serverid2`."
                )
            )
        else:
            for group in page_groups:
                is_active = group["id"] == self.active_id
                info_button = discord.ui.Button(
                    label="Info",
                    style=discord.ButtonStyle.primary,
                    custom_id=f"group:info:{group['id']}",
                )
                info_button.callback = self._info_callback(group)
                active_button = discord.ui.Button(
                    label="Active" if is_active else "Deactive",
                    style=(
                        discord.ButtonStyle.success
                        if is_active
                        else discord.ButtonStyle.danger
                    ),
                    custom_id=f"group:active:{group['id']}",
                )
                active_button.callback = self._active_callback(group)
                children.extend(
                    [
                        discord.ui.TextDisplay(f"**{group['name']}**"),
                        discord.ui.ActionRow(info_button, active_button),
                    ]
                )

        if total > GROUPS_PER_PAGE:
            prev_button = discord.ui.Button(
                label="◀",
                style=discord.ButtonStyle.secondary,
                custom_id="group:page:prev",
                disabled=self.page == 0,
            )
            prev_button.callback = self.prev_page
            next_button = discord.ui.Button(
                label="▶",
                style=discord.ButtonStyle.secondary,
                custom_id="group:page:next",
                disabled=self.page >= max_page,
            )
            next_button.callback = self.next_page
            children.extend(
                [
                    discord.ui.Separator(),
                    discord.ui.ActionRow(prev_button, next_button),
                ]
            )

        self.add_item(
            discord.ui.Container(
                *children,
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened this menu can use the buttons.",
                ephemeral=True,
            )
            return False
        return True

    def _info_callback(self, group):
        async def callback(interaction: discord.Interaction):
            if not await self._check_user(interaction):
                return
            await interaction.response.edit_message(
                view=GroupInfoView(
                    self.bot,
                    self.author_id,
                    self.server_id,
                    group,
                    self.groups,
                    self.active_id,
                    self.page,
                )
            )

        return callback

    def _active_callback(self, group):
        async def callback(interaction: discord.Interaction):
            if not await self._check_user(interaction):
                return
            if not has_allowed_support_role(interaction.user):
                await interaction.response.send_message(
                    "❌ You need administrator permissions or an allowed role to change the active group.",
                    ephemeral=True,
                )
                return
            if group["id"] != self.active_id:
                await set_active_group(self.server_id, group["id"])
            groups, active_id = await load_server_groups(self.server_id)
            self.groups = groups
            self.active_id = active_id
            self._build_layout()
            await interaction.response.edit_message(view=self)

        return callback

    async def prev_page(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        if self.page > 0:
            self.page -= 1
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def next_page(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        self.page += 1
        self._build_layout()
        await interaction.response.edit_message(view=self)


class GroupInfoView(discord.ui.LayoutView):
    def __init__(
        self,
        bot,
        author_id: int,
        server_id: int,
        group,
        groups,
        active_id,
        page: int,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.author_id = author_id
        self.server_id = server_id
        self.group = group
        self.groups = groups
        self.active_id = active_id
        self.page = page

        back_button = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.primary,
            custom_id="group:info:back",
        )
        back_button.callback = self.back

        lines = [format_guild_line(bot, sid) for sid in group["server_ids"]]
        servers_text = "\n\n".join(lines) if lines else "No servers in this group."

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    f"# {group['name']}\nServers in this group."
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(servers_text),
                discord.ui.Separator(),
                discord.ui.ActionRow(back_button),
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    async def back(self, interaction: discord.Interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened this menu can use the buttons.",
                ephemeral=True,
            )
            return
        groups, active_id = await load_server_groups(self.server_id)
        await interaction.response.edit_message(
            view=GroupListView(
                self.bot,
                self.author_id,
                self.server_id,
                groups,
                active_id,
                self.page,
            )
        )


class ServerGroupCommands(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        await ensure_ping_tables(db)

    @commands.group(name="group", aliases=["g"], invoke_without_command=True)
    @commands.guild_only()
    async def group(self, ctx: commands.Context):
        groups, active_id = await load_server_groups(ctx.guild.id)
        await ctx.send(
            view=GroupListView(
                self.bot,
                ctx.author.id,
                ctx.guild.id,
                groups,
                active_id,
            )
        )

    @group.command(name="create")
    @commands.guild_only()
    async def create(self, ctx: commands.Context, *, args: str = ""):
        name, server_ids = parse_create_args(args)
        if server_ids is None:
            await ctx.send("❌ Server IDs must be numbers: `m!group create <name> id1, id2`.")
            return
        if not name:
            await ctx.send("❌ Use: `m!group create <groupname> serverid1, serverid2`")
            return
        if len(name) > MAX_GROUP_NAME:
            await ctx.send(f"❌ Group name must be {MAX_GROUP_NAME} characters or fewer.")
            return

        unique_ids = []
        seen = set()
        for server_id in [ctx.guild.id, *server_ids]:
            if server_id not in seen:
                seen.add(server_id)
                unique_ids.append(server_id)

        if len(unique_ids) < 2:
            await ctx.send("❌ A group needs at least 2 servers.")
            return
        if len(unique_ids) > MAX_GROUP_SERVERS:
            await ctx.send(f"❌ A group can have at most {MAX_GROUP_SERVERS} servers.")
            return

        missing_bot = []
        missing_user = []
        missing_perms = []
        for server_id in unique_ids:
            guild = self.bot.get_guild(server_id)
            if guild is None:
                missing_bot.append(str(server_id))
                continue
            member = await fetch_guild_member(guild, ctx.author.id)
            if member is None:
                missing_user.append(f"{guild.name} (`{server_id}`)")
                continue
            if not has_allowed_support_role(member):
                missing_perms.append(f"{guild.name} (`{server_id}`)")

        if missing_bot:
            await ctx.send(
                "❌ Mimi is not in these servers: " + ", ".join(missing_bot)
            )
            return
        if missing_user:
            await ctx.send(
                "❌ You must be in every server in the group: " + ", ".join(missing_user)
            )
            return
        if missing_perms:
            await ctx.send(
                "❌ You need administrator permissions or an allowed role in: "
                + ", ".join(missing_perms)
            )
            return

        existing = await db.fetchval(
            "SELECT group_id FROM server_groups WHERE lower(group_name) = lower($1)",
            name,
        )
        if existing is not None:
            await ctx.send(f"❌ A group named **{name}** already exists.")
            return

        row = await db.fetchrow(
            """
            INSERT INTO server_groups (group_name, server_ids, created_by)
            VALUES ($1, $2, $3)
            RETURNING group_id, group_name
            """,
            name,
            unique_ids,
            ctx.author.id,
        )
        await activate_group_if_unset(unique_ids, row["group_id"])

        listed = "\n\n".join(format_guild_line(self.bot, sid) for sid in unique_ids)
        await ctx.send(f"✅ Created group **{row['group_name']}**.\n{listed}")

    @group.command(name="delete", aliases=["d"])
    @commands.guild_only()
    async def delete(self, ctx: commands.Context, *, name: str = ""):
        group_name = (name or "").strip().strip('"')
        if not group_name:
            await ctx.send("❌ Use: `m!g delete <name>`")
            return

        row = await db.fetchrow(
            """
            SELECT group_id, group_name, server_ids
            FROM server_groups
            WHERE lower(group_name) = lower($1)
            """,
            group_name,
        )
        if row is None:
            await ctx.send(f"❌ No group named **{group_name}**.")
            return

        server_ids = list(row["server_ids"] or [])
        if ctx.guild.id not in server_ids:
            await ctx.send("❌ This server is not in that group.")
            return

        missing_user = []
        missing_perms = []
        for server_id in server_ids:
            guild = self.bot.get_guild(server_id)
            if guild is None:
                continue
            member = await fetch_guild_member(guild, ctx.author.id)
            if member is None:
                missing_user.append(f"{guild.name} (`{server_id}`)")
                continue
            if not has_allowed_support_role(member):
                missing_perms.append(f"{guild.name} (`{server_id}`)")

        if missing_user:
            await ctx.send(
                "❌ You must be in every server in the group: " + ", ".join(missing_user)
            )
            return
        if missing_perms:
            await ctx.send(
                "❌ You need administrator permissions or an allowed role in: "
                + ", ".join(missing_perms)
            )
            return

        await db.execute(
            "DELETE FROM server_groups WHERE group_id = $1",
            row["group_id"],
        )
        await ctx.send(f"🗑️ Deleted group **{row['group_name']}**.")

    @group.command(name="reserves", aliases=["r"])
    @commands.guild_only()
    async def sync_reserves(self, ctx: commands.Context):
        if not await has_server_permission(ctx.author, "allow_reserves", db):
            await ctx.send(
                "❌ You need administrator permissions or an allowed role with Reserve Commands enabled."
            )
            return

        active_id = await db.fetchval(
            "SELECT group_id FROM server_group_active WHERE serverid = $1",
            ctx.guild.id,
        )
        if active_id is None:
            await ctx.send("❌ This server has no active group. Open `m!group` and set one to Active.")
            return

        row = await db.fetchrow(
            "SELECT group_name, server_ids FROM server_groups WHERE group_id = $1",
            active_id,
        )
        if row is None or ctx.guild.id not in (row["server_ids"] or []):
            await ctx.send("❌ The active group is no longer valid. Open `m!group` and pick another.")
            return

        dest_ids = [sid for sid in row["server_ids"] if sid != ctx.guild.id]
        if not dest_ids:
            await ctx.send("❌ There are no other servers in the active group.")
            return

        missing_bot = []
        missing_perms = []
        for server_id in dest_ids:
            guild = self.bot.get_guild(server_id)
            if guild is None:
                missing_bot.append(str(server_id))
                continue
            member = await fetch_guild_member(guild, ctx.author.id)
            if member is None or not await has_server_permission(member, "allow_reserves", db):
                missing_perms.append(f"{guild.name} (`{server_id}`)")

        if missing_bot:
            await ctx.send(
                "❌ Mimi is not in these grouped servers: " + ", ".join(missing_bot)
            )
            return
        if missing_perms:
            await ctx.send(
                "❌ You need Reserve Commands permission in: " + ", ".join(missing_perms)
            )
            return

        source_count = await db.fetchval(
            "SELECT COUNT(*) FROM reserve_pings WHERE serverid = $1",
            ctx.guild.id,
        )
        for dest_id in dest_ids:
            await db.execute("DELETE FROM reserve_pings WHERE serverid = $1", dest_id)
            await db.execute(
                """
                INSERT INTO reserve_pings (serverid, userid, pokemon_name)
                SELECT $1, userid, pokemon_name
                FROM reserve_pings
                WHERE serverid = $2
                """,
                dest_id,
                ctx.guild.id,
            )

        await refresh_reserve_cache(db)
        dest_names = ", ".join(
            (self.bot.get_guild(sid).name if self.bot.get_guild(sid) else str(sid))
            for sid in dest_ids
        )
        await ctx.send(
            f"✅ Synced reserves from **{ctx.guild.name}** to **{row['group_name']}** "
            f"({dest_names}). Copied {int(source_count or 0)} reserve(s) to "
            f"{len(dest_ids)} server(s)."
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ServerGroupCommands(bot))
