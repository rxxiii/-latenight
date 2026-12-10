"""
`,settings` — a single dashboard for server-wide configuration that used to
be scattered across several commands (`,prefix set`, `,bind staff`, etc.).
Prefix-only by design (the bot is at Discord's global slash-command cap).
"""

import discord
from discord.ext import commands

from database import db

ALLOWED_MENTIONS_SAFE = discord.AllowedMentions(users=True, roles=False, everyone=False)


def _color_display(value) -> str:
    if not value:
        return "Default"
    return f"#{str(value).lstrip('#').upper()}"


def _duration_display(seconds, zero_label="Off") -> str:
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return zero_label
    for name, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size and seconds % size == 0:
            value = seconds // size
            return f"{value}{name}"
    return f"{seconds}s"


def _parse_hex_color(value):
    if value is None:
        return True, None
    text = value.strip()
    if text == "" or text.lower() == "reset":
        return True, None
    text = text.lstrip("#")
    if len(text) not in (3, 6):
        return False, None
    try:
        int(text, 16)
    except ValueError:
        return False, None
    return True, text.upper()


def _parse_duration_seconds(text, max_seconds=None):
    """'' / '0' / 'forever' / 'permanent' -> 0. '10m' / '1h' / '7d' -> seconds."""
    text = (text or "").strip().lower()
    if text in ("", "0", "forever", "permanent", "none"):
        return 0
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    unit = text[-1]
    if unit not in units:
        raise ValueError("Duration must end in s/m/h/d/w (or 0/forever for permanent).")
    amount = float(text[:-1])
    seconds = int(amount * units[unit])
    if max_seconds is not None:
        seconds = min(seconds, max_seconds)
    return max(0, seconds)


async def member_can_manage(guild: discord.Guild, member: discord.Member) -> bool:
    if member.id == guild.owner_id:
        return True
    return member.guild_permissions.manage_guild


# ============================================================
# Modals
# ============================================================

class ServerDefaultsModal(discord.ui.Modal):
    def __init__(self, cog: "Settings", guild_id: int, row):
        super().__init__(title="Server Defaults")
        self.cog = cog
        self.guild_id = guild_id

        self.prefix_input = discord.ui.TextInput(
            default=row["prefix"] or ",", max_length=5, required=True,
        )
        self.add_item(discord.ui.Label(
            text="Command Prefix", description="Characters members type before commands. Max 5.",
            component=self.prefix_input,
        ))

        self.color_input = discord.ui.TextInput(
            default=(row["embed_color"] or ""), max_length=7, required=False,
        )
        self.add_item(discord.ui.Label(
            text="Embed Accent Color", description="#5865F2, #ffffff, or 'reset' for default.",
            component=self.color_input,
        ))

        self.timezone_input = discord.ui.TextInput(
            default=row["server_timezone"] or "UTC", max_length=50, required=True,
        )
        self.add_item(discord.ui.Label(
            text="Server Timezone", description="IANA name (e.g. America/New_York) or UTC.",
            component=self.timezone_input,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        new_prefix = self.prefix_input.value.strip()
        if not new_prefix or len(new_prefix) > 5 or any(c.isspace() for c in new_prefix):
            return await interaction.response.send_message(
                "Prefix must be 1-5 characters with no spaces.", ephemeral=True,
            )

        ok, color = _parse_hex_color(self.color_input.value)
        if not ok:
            return await interaction.response.send_message(
                "Embed color must be a hex code like `#5865F2`, or `reset`.", ephemeral=True,
            )

        timezone = self.timezone_input.value.strip() or "UTC"
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(timezone)
        except Exception:
            if timezone.upper() != "UTC":
                return await interaction.response.send_message(
                    f"`{timezone}` isn't a recognized timezone name.", ephemeral=True,
                )
            timezone = "UTC"

        await db.set_guild_config(
            self.guild_id, prefix=new_prefix, embed_color=color, server_timezone=timezone,
        )
        row = await db.get_guild_config(self.guild_id)
        view = SettingsOverviewView(self.cog, interaction.guild, row)
        await interaction.response.edit_message(view=view)


class ModerationDefaultsModal(discord.ui.Modal):
    def __init__(self, cog: "Settings", guild_id: int, row):
        super().__init__(title="Moderation Defaults")
        self.cog = cog
        self.guild_id = guild_id

        self.timeout_input = discord.ui.TextInput(
            default=_duration_display(row["default_timeout_seconds"], "10m") or "10m",
            max_length=10, required=False,
        )
        self.add_item(discord.ui.Label(
            text="Timeout (reset = 10m)",
            description="Duration when `,timeout` is run without one. Type reset for 10m.",
            component=self.timeout_input,
        ))

        self.jail_input = discord.ui.TextInput(
            default=_duration_display(row["default_jail_seconds"], "forever"),
            max_length=10, required=False,
        )
        self.add_item(discord.ui.Label(
            text="Jail (0/forever = permanent)",
            description="Duration when `,jail` is run without one.",
            component=self.jail_input,
        ))

        self.purge_input = discord.ui.TextInput(
            default=str(row["default_ban_purge_days"] or 0), max_length=1, required=False,
        )
        self.add_item(discord.ui.Label(
            text="Ban purge days (0-7)",
            description="Days of messages to delete on `,ban` by default. 0 deletes none.",
            component=self.purge_input,
        ))

        self.jail_message_input = discord.ui.TextInput(
            default=row["jail_message"] or "", max_length=1000, required=False,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(discord.ui.Label(
            text="Jail Message",
            description="Posted in the jail channel when a member is jailed. {member}/{reason}/{moderator}.",
            component=self.jail_message_input,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        try:
            timeout_seconds = _parse_duration_seconds(self.timeout_input.value or "10m", max_seconds=2419200)
            if timeout_seconds <= 0:
                timeout_seconds = 600
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)

        try:
            jail_seconds = _parse_duration_seconds(self.jail_input.value or "0")
        except ValueError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)

        try:
            purge_days = max(0, min(int(self.purge_input.value or 0), 7))
        except ValueError:
            return await interaction.response.send_message("Ban purge days must be a number 0-7.", ephemeral=True)

        await db.set_guild_config(
            self.guild_id,
            default_timeout_seconds=timeout_seconds,
            default_jail_seconds=jail_seconds,
            default_ban_purge_days=purge_days,
            jail_message=self.jail_message_input.value.strip() or None,
        )
        row = await db.get_guild_config(self.guild_id)
        view = SettingsOverviewView(self.cog, interaction.guild, row)
        await interaction.response.edit_message(view=view)


class ChannelsModal(discord.ui.Modal):
    def __init__(self, cog: "Settings", guild_id: int, row):
        super().__init__(title="Configure Channels")
        self.cog = cog
        self.guild_id = guild_id

        self.jail_channel = discord.ui.ChannelSelect(
            placeholder="Make a selection", required=False,
            channel_types=[discord.ChannelType.text],
            default_values=[discord.Object(id=row["jail_channel_id"], type=discord.TextChannel)]
            if row["jail_channel_id"] else [],
        )
        self.add_item(discord.ui.Label(
            text="Jail Channel (clear to unset)", component=self.jail_channel,
        ))

        self.mod_log_channel = discord.ui.ChannelSelect(
            placeholder="Make a selection", required=False,
            channel_types=[discord.ChannelType.text],
            default_values=[discord.Object(id=row["mod_log_channel_id"], type=discord.TextChannel)]
            if row["mod_log_channel_id"] else [],
        )
        self.add_item(discord.ui.Label(
            text="Mod Logs Channel (clear to unset)", component=self.mod_log_channel,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        await db.set_guild_config(
            self.guild_id,
            jail_channel_id=self.jail_channel.values[0].id if self.jail_channel.values else None,
            mod_log_channel_id=self.mod_log_channel.values[0].id if self.mod_log_channel.values else None,
        )
        row = await db.get_guild_config(self.guild_id)
        view = SettingsOverviewView(self.cog, interaction.guild, row)
        await interaction.response.edit_message(view=view)


class ModRolesModal(discord.ui.Modal):
    def __init__(self, cog: "Settings", guild_id: int, row):
        super().__init__(title="Configure Mod Roles")
        self.cog = cog
        self.guild_id = guild_id

        self.fields = {}
        specs = (
            ("jail_role_id", "Jail Role (clear to unset)"),
            ("mute_role_id", "Mute Role (clear to unset)"),
            ("reaction_mute_role_id", "Reaction Mute Role (clear to unset)"),
            ("image_mute_role_id", "Image Mute Role (clear to unset)"),
        )
        for column, label in specs:
            select = discord.ui.RoleSelect(
                placeholder="Make a selection", required=False,
                default_values=[discord.Object(id=row[column], type=discord.Role)] if row[column] else [],
            )
            self.fields[column] = select
            self.add_item(discord.ui.Label(text=label, component=select))

    async def on_submit(self, interaction: discord.Interaction):
        updates = {
            column: (select.values[0].id if select.values else None)
            for column, select in self.fields.items()
        }
        await db.set_guild_config(self.guild_id, **updates)
        row = await db.get_guild_config(self.guild_id)
        view = SettingsOverviewView(self.cog, interaction.guild, row)
        await interaction.response.edit_message(view=view)


class UtilityRolesModal(discord.ui.Modal):
    def __init__(self, cog: "Settings", guild_id: int, row):
        super().__init__(title="Configure Utility Roles")
        self.cog = cog
        self.guild_id = guild_id

        self.booster_base = discord.ui.RoleSelect(
            placeholder="Make a selection", required=False,
            default_values=[discord.Object(id=row["booster_base_role_id"], type=discord.Role)]
            if row["booster_base_role_id"] else [],
        )
        self.add_item(discord.ui.Label(
            text="Booster Base Role (clear to unset)", component=self.booster_base,
        ))

        self.booster_award = discord.ui.RoleSelect(
            placeholder="Make a selection", required=False,
            default_values=[discord.Object(id=row["booster_award_role_id"], type=discord.Role)]
            if row["booster_award_role_id"] else [],
        )
        self.add_item(discord.ui.Label(
            text="Booster Award Role (clear to unset)", component=self.booster_award,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        await db.set_guild_config(
            self.guild_id,
            booster_base_role_id=self.booster_base.values[0].id if self.booster_base.values else None,
            booster_award_role_id=self.booster_award.values[0].id if self.booster_award.values else None,
        )
        row = await db.get_guild_config(self.guild_id)
        view = SettingsOverviewView(self.cog, interaction.guild, row)
        await interaction.response.edit_message(view=view)


# ============================================================
# View
# ============================================================

class BaseSettingsView(discord.ui.LayoutView):
    def __init__(self, cog: "Settings"):
        super().__init__(timeout=300)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return False
        if await member_can_manage(interaction.guild, interaction.user):
            return True
        await interaction.response.send_message(
            "You need **Manage Server** to edit settings.", ephemeral=True,
        )
        return False


class SettingsOverviewView(BaseSettingsView):
    def __init__(self, cog: "Settings", guild: discord.Guild, row):
        super().__init__(cog)
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay(
            "🛠️ **Server Settings**\nConfigure server defaults, channels, and moderation roles"
        ))
        container.add_item(discord.ui.Separator())

        defaults_text = discord.ui.TextDisplay(
            f"**Server Defaults**\n"
            f"Prefix: `{row['prefix'] or ','}`\n"
            f"Timezone: {row['server_timezone'] or 'UTC'}\n"
            f"Embed Color: {_color_display(row['embed_color'])}"
        )
        defaults_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_defaults(interaction: discord.Interaction):
            fresh = await db.get_guild_config(interaction.guild.id)
            await interaction.response.send_modal(ServerDefaultsModal(self.cog, interaction.guild.id, fresh))

        defaults_btn.callback = _edit_defaults
        container.add_item(discord.ui.Section(defaults_text, accessory=defaults_btn))

        mod_text = discord.ui.TextDisplay(
            f"**Moderation Defaults**\n"
            f"Timeout: {_duration_display(row['default_timeout_seconds'], '10m')} • "
            f"Jail: {_duration_display(row['default_jail_seconds'], 'Permanent')}\n"
            f"Ban purge: {row['default_ban_purge_days'] or 0}d"
        )
        mod_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_mod(interaction: discord.Interaction):
            fresh = await db.get_guild_config(interaction.guild.id)
            await interaction.response.send_modal(ModerationDefaultsModal(self.cog, interaction.guild.id, fresh))

        mod_btn.callback = _edit_mod
        container.add_item(discord.ui.Section(mod_text, accessory=mod_btn))

        enforced = bool(row["reason_enforcement"])
        reason_text = discord.ui.TextDisplay(
            "**Reason Enforcement**\n"
            "Requires staff to supply a reason for timeout, jail, kick, and ban.\n"
            f"Currently **{'on' if enforced else 'off'}**."
        )
        reason_btn = discord.ui.Button(
            label="Disable" if enforced else "Enable",
            style=discord.ButtonStyle.danger if enforced else discord.ButtonStyle.success,
        )

        async def _toggle_reason(interaction: discord.Interaction):
            fresh = await db.get_guild_config(interaction.guild.id)
            await db.set_guild_config(
                interaction.guild.id,
                reason_enforcement=0 if fresh["reason_enforcement"] else 1,
            )
            new_row = await db.get_guild_config(interaction.guild.id)
            view = SettingsOverviewView(self.cog, interaction.guild, new_row)
            await interaction.response.edit_message(view=view)

        reason_btn.callback = _toggle_reason
        container.add_item(discord.ui.Section(reason_text, accessory=reason_btn))

        jail_ch = f"<#{row['jail_channel_id']}>" if row["jail_channel_id"] else "Not set"
        mod_log_ch = f"<#{row['mod_log_channel_id']}>" if row["mod_log_channel_id"] else "Not set"
        channels_text = discord.ui.TextDisplay(
            f"**Server Channels**\nJail: {jail_ch}\nMod Logs: {mod_log_ch}"
        )
        channels_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_channels(interaction: discord.Interaction):
            fresh = await db.get_guild_config(interaction.guild.id)
            await interaction.response.send_modal(ChannelsModal(self.cog, interaction.guild.id, fresh))

        channels_btn.callback = _edit_channels
        container.add_item(discord.ui.Section(channels_text, accessory=channels_btn))

        def _role_or_unset(role_id):
            return f"<@&{role_id}>" if role_id else "Not set"

        roles_text = discord.ui.TextDisplay(
            "**Moderation Roles**\n"
            f"Jail: {_role_or_unset(row['jail_role_id'])}\n"
            f"Mute: {_role_or_unset(row['mute_role_id'])}\n"
            f"Reaction Mute: {_role_or_unset(row['reaction_mute_role_id'])}\n"
            f"Image Mute: {_role_or_unset(row['image_mute_role_id'])}"
        )
        roles_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_roles(interaction: discord.Interaction):
            fresh = await db.get_guild_config(interaction.guild.id)
            await interaction.response.send_modal(ModRolesModal(self.cog, interaction.guild.id, fresh))

        roles_btn.callback = _edit_roles
        container.add_item(discord.ui.Section(roles_text, accessory=roles_btn))

        utility_text = discord.ui.TextDisplay(
            "**Utility Roles**\n"
            f"Booster Base: {_role_or_unset(row['booster_base_role_id'])}\n"
            f"Booster Award: {_role_or_unset(row['booster_award_role_id'])}"
        )
        utility_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_utility(interaction: discord.Interaction):
            fresh = await db.get_guild_config(interaction.guild.id)
            await interaction.response.send_modal(UtilityRolesModal(self.cog, interaction.guild.id, fresh))

        utility_btn.callback = _edit_utility
        container.add_item(discord.ui.Section(utility_text, accessory=utility_btn))

        self.add_item(container)


# ============================================================
# Cog
# ============================================================

class Settings(commands.Cog):
    """,settings — a single dashboard for server configuration."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(
        name="settings", aliases=["config", "serversettings"],
        description="View and edit this server's configuration.",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def settings_cmd(self, ctx: commands.Context):
        row = await db.get_guild_config(ctx.guild.id)
        view = SettingsOverviewView(self, ctx.guild, row)
        await ctx.send(view=view)


async def setup(bot: commands.Bot):
    await bot.add_cog(Settings(bot))
