import discord
from discord.ext import commands

from database import db
from functions import (
    get_allowed_role_ids,
    get_allowed_role_perms,
    has_server_permission,
    invalidate_server_settings_cache,
    set_allowed_role_perm,
)


async def get_server_settings(server_id: int):
    await db.execute(
        """
        INSERT INTO server_settings (serverid)
        VALUES ($1)
        ON CONFLICT (serverid) DO NOTHING
        """,
        server_id,
    )
    return await db.fetchrow(
        """
        SELECT naming, shiny_hunt_prio, ping_shiny, ping_collection,
               ping_reserves, ping_type, ping_region, copy_support,
               allow_reserves, allow_category, allow_settings,
               main_starboard, shiny_starboard, gmax_starboard
        FROM server_settings
        WHERE serverid = $1
        """,
        server_id,
    )

class ServerSettingsView(discord.ui.LayoutView):
    def __init__(self, author_id: int, server_id: int, naming_enabled: bool = True, shiny_hunt_prio: bool = False):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.server_id = server_id
        self.naming_enabled = naming_enabled
        self.shiny_hunt_prio = shiny_hunt_prio

        self.naming_button = discord.ui.Button(
            label="Open",
            style=discord.ButtonStyle.primary,
            custom_id="settings:naming",
        )
        self.naming_button.callback = self.naming

        self.pings_button = discord.ui.Button(
            label="Open",
            style=discord.ButtonStyle.primary,
            custom_id="settings:pings",
        )
        self.pings_button.callback = self.role_and_pings

        self.starboard_button = discord.ui.Button(
            label="Open",
            style=discord.ButtonStyle.primary,
            custom_id="settings:starboard",
        )
        self.starboard_button.callback = self.starboard

        self.allowed_role_button = discord.ui.Button(
            label="Open",
            style=discord.ButtonStyle.primary,
            custom_id="settings:allowed-role",
        )
        self.allowed_role_button.callback = self.allowed_role

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "# Server Settings\nConfigure settings for Mimi in your server."
                ),
                discord.ui.Separator(),
                discord.ui.Section(
                    "**Naming**\n-# Configure server naming preferences.",
                    accessory=self.naming_button,
                ),
                discord.ui.Section(
                    "**Role and Pings**\n-# Turn spawn pings on or off for this server.",
                    accessory=self.pings_button,
                ),
                discord.ui.Section(
                    "**Starboard**\n-# Configure the server starboard.",
                    accessory=self.starboard_button,
                ),
                discord.ui.Section(
                    "**Allowed role**\n-# Choose allowed roles and what they can manage.",
                    accessory=self.allowed_role_button,
                ),
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened these settings can use the buttons.",
                ephemeral=True,
            )
            return False
        return True

    async def _check_admin(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "❌ Only server administrators can change settings.",
                ephemeral=True,
            )
            return False
        return True

    async def _check_configure(self, interaction: discord.Interaction) -> bool:
        if await has_server_permission(interaction.user, "allow_settings", db):
            return True
        await interaction.response.send_message(
            "❌ You need administrator permissions or an allowed role with Configure Server Settings enabled.",
            ephemeral=True,
        )
        return False

    async def naming(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        settings = await get_server_settings(self.server_id)
        await interaction.response.edit_message(
            view=NamingSettingsView(
                self.author_id,
                self.server_id,
                settings["naming"],
                settings["shiny_hunt_prio"],
                settings["copy_support"],
            )
        )

    async def role_and_pings(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        settings = await get_server_settings(self.server_id)
        await interaction.response.edit_message(
            view=RolePingsSettingsView(
                self.author_id,
                self.server_id,
                settings,
            )
        )

    async def starboard(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        settings = await get_server_settings(self.server_id)
        await interaction.response.edit_message(
            view=StarboardSettingsView(
                self.author_id,
                self.server_id,
                settings["main_starboard"],
                settings["shiny_starboard"],
                settings["gmax_starboard"],
            )
        )

    async def allowed_role(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        settings = await get_server_settings(self.server_id)
        await interaction.response.edit_message(
            view=AllowedRoleListView(
                self.author_id,
                self.server_id,
                settings["naming"],
                settings["shiny_hunt_prio"],
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ServerSettings(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="naming")
    @commands.guild_only()
    async def enable_naming(self, ctx: commands.Context):
        if ctx.author.id != 760720549092917248:
            await ctx.send("❌ You do not have permission to use this command.")
            return

        await db.execute(
            """
            INSERT INTO server_settings (serverid, naming)
            VALUES ($1, TRUE)
            ON CONFLICT (serverid) DO UPDATE SET naming = TRUE
            """,
            ctx.guild.id,
        )
        invalidate_server_settings_cache(ctx.guild.id)
        await ctx.send(
            "✅ Naming has been enabled for this server. Server admins can turn it off in `m!settings`."
        )

    @commands.command(name="settings")
    @commands.guild_only()
    async def settings(self, ctx: commands.Context):
        settings = await get_server_settings(ctx.guild.id)
        await ctx.send(
            view=ServerSettingsView(
                ctx.author.id,
                ctx.guild.id,
                settings["naming"],
                settings["shiny_hunt_prio"],
            )
        )


class NamingSettingsView(discord.ui.LayoutView):
    def __init__(
        self,
        author_id: int,
        server_id: int,
        naming_enabled: bool = True,
        shiny_hunt_prio: bool = False,
        copy_support: bool = True,
    ):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.server_id = server_id
        self.naming_enabled = naming_enabled
        self.shiny_hunt_prio = shiny_hunt_prio
        self.copy_support = True if copy_support is None else bool(copy_support)
        self._build_layout()

    def _build_layout(self):
        self.clear_items()

        naming_button = discord.ui.Button(
            label="On" if self.naming_enabled else "Off",
            style=discord.ButtonStyle.success if self.naming_enabled else discord.ButtonStyle.danger,
            custom_id="settings:naming:toggle",
        )
        naming_button.callback = self.toggle_naming

        shiny_hunt_prio_button = discord.ui.Button(
            label="On" if self.shiny_hunt_prio else "Off",
            style=discord.ButtonStyle.success if self.shiny_hunt_prio else discord.ButtonStyle.danger,
            custom_id="settings:shiny-hunt-prio:toggle",
        )
        shiny_hunt_prio_button.callback = self.toggle_shiny_hunt_prio

        copy_support_button = discord.ui.Button(
            label="On" if self.copy_support else "Off",
            style=discord.ButtonStyle.success if self.copy_support else discord.ButtonStyle.danger,
            custom_id="settings:copy-support:toggle",
        )
        copy_support_button.callback = self.toggle_copy_support

        back_button = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.primary,
            custom_id="settings:naming:back",
        )
        back_button.callback = self.back

        naming_status = "✅ **Enabled**" if self.naming_enabled else "❌ **Disabled**"
        shiny_hunt_prio_status = "✅ **Enabled**" if self.shiny_hunt_prio else "❌ **Disabled**"
        copy_support_status = "✅ **Enabled**" if self.copy_support else "❌ **Disabled**"

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "# Naming settings\nConfigure how Mimi names spawns in your server."
                ),
                discord.ui.Separator(),
                discord.ui.Section(
                    f"**Naming**\n{naming_status}\n-# Allow Mimi to name PokeTwo spawns in your server.",
                    accessory=naming_button,
                ),
                discord.ui.Section(
                    f"**Shiny Hunt Priority**\n{shiny_hunt_prio_status}\n-# Give shiny hunt pings priority over collection pings. Reserves remain highest priority.",
                    accessory=shiny_hunt_prio_button,
                ),
                discord.ui.Section(
                    f"**Copy-Support**\n{copy_support_status}\n-# Show the Pokétwo copy command under spawn names.",
                    accessory=copy_support_button,
                ),
                discord.ui.Separator(),
                discord.ui.ActionRow(back_button),
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened these settings can use the buttons.",
                ephemeral=True,
            )
            return False
        return True

    async def _check_configure(self, interaction: discord.Interaction) -> bool:
        if await has_server_permission(interaction.user, "allow_settings", db):
            return True
        await interaction.response.send_message(
            "❌ You need administrator permissions or an allowed role with Configure Server Settings enabled.",
            ephemeral=True,
        )
        return False

    async def toggle_naming(self, interaction: discord.Interaction):
        if not await self._check_user(interaction) or not await self._check_configure(interaction):
            return
        self.naming_enabled = not self.naming_enabled
        await db.execute(
            "UPDATE server_settings SET naming = $1 WHERE serverid = $2",
            self.naming_enabled,
            self.server_id,
        )
        invalidate_server_settings_cache(self.server_id)
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def toggle_shiny_hunt_prio(self, interaction: discord.Interaction):
        if not await self._check_user(interaction) or not await self._check_configure(interaction):
            return
        self.shiny_hunt_prio = not self.shiny_hunt_prio
        await db.execute(
            "UPDATE server_settings SET shiny_hunt_prio = $1 WHERE serverid = $2",
            self.shiny_hunt_prio,
            self.server_id,
        )
        invalidate_server_settings_cache(self.server_id)
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def toggle_copy_support(self, interaction: discord.Interaction):
        if not await self._check_user(interaction) or not await self._check_configure(interaction):
            return
        self.copy_support = not self.copy_support
        await db.execute(
            "UPDATE server_settings SET copy_support = $1 WHERE serverid = $2",
            self.copy_support,
            self.server_id,
        )
        invalidate_server_settings_cache(self.server_id)
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def back(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        await interaction.response.edit_message(
            view=ServerSettingsView(
                self.author_id,
                self.server_id,
                self.naming_enabled,
                self.shiny_hunt_prio,
            )
        )


PING_TOGGLE_FIELDS = (
    ("ping_shiny", "Shiny Hunt Pings", "Ping users hunting this spawn."),
    ("ping_collection", "Collection Pings", "Ping users collecting this spawn."),
    ("ping_reserves", "Reserve Pings", "Ping users who reserved this spawn."),
    ("ping_type", "Type Pings", "Ping users with a matching type quest ping."),
    ("ping_region", "Region Pings", "Ping users with a matching region quest ping."),
)


class RolePingsSettingsView(discord.ui.LayoutView):
    def __init__(self, author_id: int, server_id: int, settings):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.server_id = server_id
        self.naming_enabled = bool(settings["naming"])
        self.shiny_hunt_prio = bool(settings["shiny_hunt_prio"])
        self.ping_flags = {
            field: True if settings[field] is None else bool(settings[field])
            for field, _, _ in PING_TOGGLE_FIELDS
        }
        self._build_layout()

    def _toggle_button(self, field: str):
        enabled = self.ping_flags[field]
        button = discord.ui.Button(
            label="On" if enabled else "Off",
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.danger,
            custom_id=f"settings:pings:{field}",
        )

        async def callback(interaction: discord.Interaction, ping_field=field):
            await self.toggle_ping(interaction, ping_field)

        button.callback = callback
        return button

    def _build_layout(self):
        self.clear_items()
        sections = []
        for field, title, hint in PING_TOGGLE_FIELDS:
            status = "✅ **Enabled**" if self.ping_flags[field] else "❌ **Disabled**"
            sections.append(
                discord.ui.Section(
                    f"**{title}**\n{status}\n-# {hint}",
                    accessory=self._toggle_button(field),
                )
            )

        back_button = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.primary,
            custom_id="settings:pings:back",
        )
        back_button.callback = self.back

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "# Role and Pings\nChoose which spawn pings Mimi can send in this server."
                ),
                discord.ui.Separator(),
                *sections,
                discord.ui.Separator(),
                discord.ui.ActionRow(back_button),
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened these settings can use the buttons.",
                ephemeral=True,
            )
            return False
        return True

    async def _check_configure(self, interaction: discord.Interaction) -> bool:
        if await has_server_permission(interaction.user, "allow_settings", db):
            return True
        await interaction.response.send_message(
            "❌ You need administrator permissions or an allowed role with Configure Server Settings enabled.",
            ephemeral=True,
        )
        return False

    async def toggle_ping(self, interaction: discord.Interaction, field: str):
        if not await self._check_user(interaction) or not await self._check_configure(interaction):
            return
        self.ping_flags[field] = not self.ping_flags[field]
        await db.execute(
            f"UPDATE server_settings SET {field} = $1 WHERE serverid = $2",
            self.ping_flags[field],
            self.server_id,
        )
        invalidate_server_settings_cache(self.server_id)
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def back(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        await interaction.response.edit_message(
            view=ServerSettingsView(
                self.author_id,
                self.server_id,
                self.naming_enabled,
                self.shiny_hunt_prio,
            )
        )


class StarboardSettingsView(discord.ui.LayoutView):
    def __init__(self, author_id: int, server_id: int, main_starboard=None, shiny_starboard=None, gmax_starboard=None):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.server_id = server_id
        self.main_starboard = main_starboard
        self.shiny_starboard = shiny_starboard
        self.gmax_starboard = gmax_starboard
        self._build_layout()

    def _build_layout(self):
        self.clear_items()

        main_select_kwargs = {
            "placeholder": "Select main starboard channel",
            "channel_types": [discord.ChannelType.text],
            "custom_id": "settings:starboard:main-channel",
            "min_values": 0,
            "required": False,
        }
        if self.main_starboard is not None:
            main_select_kwargs["default_values"] = [discord.Object(id=int(self.main_starboard))]
        self.main_select = discord.ui.ChannelSelect(**main_select_kwargs)
        self.main_select.callback = self.select_main_channel

        shiny_select_kwargs = {
            "placeholder": "Select shiny board channel",
            "channel_types": [discord.ChannelType.text],
            "custom_id": "settings:starboard:shiny-channel",
            "min_values": 0,
            "required": False,
        }
        if self.shiny_starboard is not None:
            shiny_select_kwargs["default_values"] = [discord.Object(id=int(self.shiny_starboard))]
        self.shiny_select = discord.ui.ChannelSelect(**shiny_select_kwargs)
        self.shiny_select.callback = self.select_shiny_channel

        gmax_select_kwargs = {
            "placeholder": "Select Gmax board channel",
            "channel_types": [discord.ChannelType.text],
            "custom_id": "settings:starboard:gmax-channel",
            "min_values": 0,
            "required": False,
        }
        if self.gmax_starboard is not None:
            gmax_select_kwargs["default_values"] = [discord.Object(id=int(self.gmax_starboard))]
        self.gmax_select = discord.ui.ChannelSelect(**gmax_select_kwargs)
        self.gmax_select.callback = self.select_gmax_channel

        back_button = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.primary,
            custom_id="settings:starboard:back",
        )
        back_button.callback = self.back

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "# Starboard settings\nConfigure channels for each type of catch."
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "**Main Starboard**\n-# Shows shiny, Gmax, high IV, and low IV catches."
                ),
                discord.ui.ActionRow(self.main_select),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "**Shiny Board**\n-# Shows shiny catches only."
                ),
                discord.ui.ActionRow(self.shiny_select),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "**Gmax Board**\n-# Shows Gmax catches only."
                ),
                discord.ui.ActionRow(self.gmax_select),
                discord.ui.Separator(),
                discord.ui.ActionRow(back_button),
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened these settings can use the buttons.",
                ephemeral=True,
            )
            return False
        return True

    async def _check_configure(self, interaction: discord.Interaction) -> bool:
        if await has_server_permission(interaction.user, "allow_settings", db):
            return True
        await interaction.response.send_message(
            "❌ You need administrator permissions or an allowed role with Configure Server Settings enabled.",
            ephemeral=True,
        )
        return False

    async def _confirm_channel(self, interaction: discord.Interaction, board_name: str, selector):
        if not await self._check_user(interaction) or not await self._check_configure(interaction):
            return
        channel = selector.values[0] if selector.values else None

        column_by_board = {
            "Main Starboard": "main_starboard",
            "Shiny Board": "shiny_starboard",
            "Gmax Board": "gmax_starboard",
        }
        await db.execute(
            f"UPDATE server_settings SET {column_by_board[board_name]} = $1 WHERE serverid = $2",
            channel.id if channel is not None else None,
            self.server_id,
        )
        channel_name = channel.mention if channel is not None else "no channel"
        await interaction.response.send_message(
            f"✅ {board_name} channel saved: {channel_name}.",
            ephemeral=True,
        )

    async def select_main_channel(self, interaction: discord.Interaction):
        await self._confirm_channel(interaction, "Main Starboard", self.main_select)

    async def select_shiny_channel(self, interaction: discord.Interaction):
        await self._confirm_channel(interaction, "Shiny Board", self.shiny_select)

    async def select_gmax_channel(self, interaction: discord.Interaction):
        await self._confirm_channel(interaction, "Gmax Board", self.gmax_select)

    async def back(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        settings = await get_server_settings(self.server_id)
        await interaction.response.edit_message(
            view=ServerSettingsView(
                self.author_id,
                self.server_id,
                settings["naming"],
                settings["shiny_hunt_prio"],
            )
        )


ALLOWED_PERM_FIELDS = (
    ("allow_reserves", "Reserve Commands", "Let this role use reserve commands."),
    ("allow_category", "Category Edit/Create", "Let this role create and edit categories."),
    ("allow_settings", "Configure Server Settings of Mimi", "Let this role change Mimi server settings."),
)
ALLOWED_ROLES_PER_PAGE = 5
NO_ROLE_PINGS = discord.AllowedMentions.none()


class AllowedRoleListView(discord.ui.LayoutView):
    def __init__(
        self,
        author_id: int,
        server_id: int,
        naming_enabled: bool = True,
        shiny_hunt_prio: bool = False,
        page: int = 0,
    ):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.server_id = server_id
        self.naming_enabled = naming_enabled
        self.shiny_hunt_prio = shiny_hunt_prio
        self.page = page
        self.allowed_role_ids = get_allowed_role_ids(server_id)
        self._build_layout()

    def _build_layout(self):
        self.clear_items()
        self.allowed_role_ids = get_allowed_role_ids(self.server_id)
        total = len(self.allowed_role_ids)
        max_page = max(0, (total - 1) // ALLOWED_ROLES_PER_PAGE) if total else 0
        self.page = min(self.page, max_page)
        start = self.page * ALLOWED_ROLES_PER_PAGE
        page_role_ids = self.allowed_role_ids[start : start + ALLOWED_ROLES_PER_PAGE]

        children = [
            discord.ui.TextDisplay(
                "# Allowed role\nRoles added with `m!allow` and what they can manage."
            ),
            discord.ui.Separator(),
        ]
        if not page_role_ids:
            children.append(discord.ui.TextDisplay("No allowed roles yet."))
        else:
            for index, role_id in enumerate(page_role_ids):
                button = discord.ui.Button(
                    label="Edit",
                    style=discord.ButtonStyle.primary,
                    custom_id=f"settings:allowed-role:edit:{start + index}",
                )
                button.callback = self._edit_callback(role_id)
                children.append(
                    discord.ui.Section(
                        f"<@&{role_id}>",
                        accessory=button,
                    )
                )

        children.append(discord.ui.Separator())
        children.append(
            discord.ui.TextDisplay("-# Use `m!allow @role` to add a role.")
        )

        if total > ALLOWED_ROLES_PER_PAGE:
            prev_button = discord.ui.Button(
                label="◀",
                style=discord.ButtonStyle.secondary,
                custom_id="settings:allowed-role:page:prev",
                disabled=self.page == 0,
            )
            prev_button.callback = self.prev_page
            next_button = discord.ui.Button(
                label="▶",
                style=discord.ButtonStyle.secondary,
                custom_id="settings:allowed-role:page:next",
                disabled=self.page >= max_page,
            )
            next_button.callback = self.next_page
            children.append(discord.ui.ActionRow(prev_button, next_button))

        back_button = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.primary,
            custom_id="settings:allowed-role:back",
        )
        back_button.callback = self.back
        children.append(discord.ui.ActionRow(back_button))

        self.add_item(
            discord.ui.Container(
                *children,
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    def _edit_callback(self, role_id: int):
        async def callback(interaction: discord.Interaction):
            if not await self._check_user(interaction):
                return
            if not await self._check_admin(interaction):
                return
            perms = get_allowed_role_perms(self.server_id, role_id)
            if perms is None:
                self._build_layout()
                return await interaction.response.edit_message(
                    view=self,
                    allowed_mentions=NO_ROLE_PINGS,
                )
            await interaction.response.edit_message(
                view=AllowedRoleEditView(
                    self.author_id,
                    self.server_id,
                    role_id,
                    perms,
                    self.naming_enabled,
                    self.shiny_hunt_prio,
                    self.page,
                ),
                allowed_mentions=NO_ROLE_PINGS,
            )

        return callback

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened these settings can use the buttons.",
                ephemeral=True,
            )
            return False
        return True

    async def _check_admin(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "❌ Only server administrators can change allowed role permissions.",
                ephemeral=True,
            )
            return False
        return True

    async def prev_page(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        if self.page > 0:
            self.page -= 1
        self._build_layout()
        await interaction.response.edit_message(view=self, allowed_mentions=NO_ROLE_PINGS)

    async def next_page(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        max_page = max(0, (len(self.allowed_role_ids) - 1) // ALLOWED_ROLES_PER_PAGE)
        if self.page < max_page:
            self.page += 1
        self._build_layout()
        await interaction.response.edit_message(view=self, allowed_mentions=NO_ROLE_PINGS)

    async def back(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        await interaction.response.edit_message(
            view=ServerSettingsView(
                self.author_id,
                self.server_id,
                self.naming_enabled,
                self.shiny_hunt_prio,
            ),
            allowed_mentions=NO_ROLE_PINGS,
        )


class AllowedRoleEditView(discord.ui.LayoutView):
    def __init__(
        self,
        author_id: int,
        server_id: int,
        role_id: int,
        perm_flags: dict,
        naming_enabled: bool = True,
        shiny_hunt_prio: bool = False,
        page: int = 0,
    ):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.server_id = server_id
        self.role_id = role_id
        self.perm_flags = {
            field: bool(perm_flags.get(field, False))
            for field, _, _ in ALLOWED_PERM_FIELDS
        }
        self.naming_enabled = naming_enabled
        self.shiny_hunt_prio = shiny_hunt_prio
        self.page = page
        self._build_layout()

    def _toggle_button(self, field: str):
        enabled = self.perm_flags[field]
        button = discord.ui.Button(
            label="On" if enabled else "Off",
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.danger,
            custom_id=f"settings:allowed-role:{self.role_id}:{field}",
        )

        async def callback(interaction: discord.Interaction, perm_field=field):
            await self.toggle_perm(interaction, perm_field)

        button.callback = callback
        return button

    def _build_layout(self):
        self.clear_items()
        sections = []
        for field, title, hint in ALLOWED_PERM_FIELDS:
            status = "✅ **Enabled**" if self.perm_flags[field] else "❌ **Disabled**"
            sections.append(
                discord.ui.Section(
                    f"**{title}**\n{status}\n-# {hint}",
                    accessory=self._toggle_button(field),
                )
            )

        back_button = discord.ui.Button(
            label="Back",
            style=discord.ButtonStyle.primary,
            custom_id="settings:allowed-role:edit-back",
        )
        back_button.callback = self.back

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "# Allowed role\nPermissions for the selected role."
                ),
                discord.ui.Separator(),
                discord.ui.TextDisplay(f"**Selected role**\n<@&{self.role_id}>"),
                discord.ui.Separator(),
                *sections,
                discord.ui.Separator(),
                discord.ui.ActionRow(back_button),
                accent_color=discord.Color.from_rgb(47, 49, 54),
            )
        )

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "❌ Only the person who opened these settings can use the buttons.",
                ephemeral=True,
            )
            return False
        return True

    async def _check_admin(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "❌ Only server administrators can change allowed role permissions.",
                ephemeral=True,
            )
            return False
        return True

    async def toggle_perm(self, interaction: discord.Interaction, field: str):
        if not await self._check_user(interaction) or not await self._check_admin(interaction):
            return
        updated = set_allowed_role_perm(
            self.server_id,
            self.role_id,
            field,
            not self.perm_flags[field],
        )
        if updated is None:
            return await interaction.response.edit_message(
                view=AllowedRoleListView(
                    self.author_id,
                    self.server_id,
                    self.naming_enabled,
                    self.shiny_hunt_prio,
                    self.page,
                ),
                allowed_mentions=NO_ROLE_PINGS,
            )
        self.perm_flags = {
            perm_field: bool(updated.get(perm_field, False))
            for perm_field, _, _ in ALLOWED_PERM_FIELDS
        }
        self._build_layout()
        await interaction.response.edit_message(view=self, allowed_mentions=NO_ROLE_PINGS)

    async def back(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        await interaction.response.edit_message(
            view=AllowedRoleListView(
                self.author_id,
                self.server_id,
                self.naming_enabled,
                self.shiny_hunt_prio,
                self.page,
            ),
            allowed_mentions=NO_ROLE_PINGS,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ServerSettings(bot))
