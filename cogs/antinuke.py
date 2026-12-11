import datetime
import json
import time
from collections import defaultdict, deque
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from database import db

ON_WORDS = ("on", "enable", "enabled", "true", "yes", "1")
PUNISHMENTS = ("ban", "kick", "strip", "timeout")
PUNISH_LABELS = {"ban": "Ban", "kick": "Kick", "strip": "Strip Roles", "timeout": "Timeout"}
PUNISH_DESCS = {"ban": "Ban the user", "kick": "Kick the user", "strip": "Remove all roles",
                "timeout": "Strip roles and timeout 3 days"}

# ============================================================
# module catalogue: key -> (category, label, desc, rate_desc, default_enabled,
#                            default_do, default_threshold, default_time, default_cmdprotect)
# ============================================================
MODULE_DEFS = {
    # Every module here defaults to OFF (the 5th field, default_enabled) —
    # nothing should act until an admin explicitly turns it on themselves.
    "ban":            ("member", "Ban", "Punish members who ban others in bulk", "ban", False, "strip", 3, 60, True),
    "kick":           ("member", "Kick", "Punish members who kick others in bulk", "kick", False, "strip", 1, 60, True),
    "timeout":        ("member", "Timeout", "Punish members who time out others in bulk", "timeout", False, "strip", 3, 60, True),
    "mute":           ("member", "Mute", "Strip roles when a member mutes others in bulk", "mute", False, "strip", 3, 60, False),
    "prune":          ("member", "Prune", "Punish members who prune others", "prune", False, "strip", 1, 60, False),

    "channel_create": ("structure", "Channel Create", "Stop mass channel creation", "channel create", False, "strip", 1, 60, True),
    "channel_delete": ("structure", "Channel Delete", "Stop mass channel deletion", "channel delete", False, "strip", 1, 60, True),
    "channel_update": ("structure", "Channel Update", "Stop mass channel permission edits", "channel update", False, "strip", 1, 60, False),
    "role_create":    ("structure", "Role Create", "Stop mass role creation", "role create", False, "strip", 2, 60, True),
    "role_delete":    ("structure", "Role Delete", "Stop mass role deletion", "role delete", False, "strip", 2, 60, True),
    "role_update":    ("structure", "Role Update", "Stop mass role permission edits", "role update", False, "strip", 1, 60, False),
    "emoji":          ("structure", "Emoji", "Stop mass emoji and sticker deletion", "emoji/sticker", False, "strip", 1, 60, False),
    "invite_delete":  ("structure", "Invite Delete", "Stop invites being mass deleted", "invite delete", False, "strip", 1, 60, False),

    "botadd":         ("integrations", "Bot Add", "Punish members who add bots", "bot add", False, "strip", 1, 60, False),
    "vanity":         ("integrations", "Vanity", "Stop the vanity URL being changed", "vanity change", False, "strip", 1, 60, False),
    "webhook":        ("integrations", "Webhook", "Stop webhooks being created", "webhook create", False, "strip", 1, 60, True),
    "webhook_spam":   ("integrations", "Webhook Spam", "Stop webhooks spamming messages", "webhook message", False, "strip", 5, 10, False),
    "external_apps":  ("integrations", "External Apps", "Stop external apps and bots joining", "integration add", False, "strip", 1, 60, False),
}

CATEGORY_ORDER = ("member", "structure", "integrations")
CATEGORY_INFO = {
    "member": ("🛡️", "Member Defense", "Protect against mass bans, kicks, timeouts and prunes."),
    "structure": ("🗂️", "Server Structure", "Protect channels, roles, emojis and invites from mass edits."),
    "integrations": ("🤖", "Integrations & Access", "Protect against rogue bots, webhooks and vanity changes."),
}

PROTECTED_PERMS = [
    ("administrator", "Administrator", "Full server access"),
    ("ban_members", "Ban Members", "Can ban users"),
    ("kick_members", "Kick Members", "Can kick users"),
    ("manage_guild", "Manage Server", "Can change server settings"),
    ("manage_channels", "Manage Channels", "Can edit channels"),
    ("manage_roles", "Manage Roles", "Can edit roles"),
    ("manage_webhooks", "Manage Webhooks", "Can create webhooks"),
    ("mention_everyone", "Mention Everyone", "Can @everyone"),
    ("moderate_members", "Moderate Members", "Can timeout users"),
    ("manage_expressions", "Manage Expressions", "Can edit emojis/stickers"),
]
PERM_LABELS = {k: lbl for k, lbl, _ in PROTECTED_PERMS}


def is_on(value: str) -> bool:
    return str(value).lower() in ON_WORDS


def _default_module(key: str) -> dict:
    _, _, _, _, en, do, th, tm, cp = MODULE_DEFS[key]
    return {"enabled": 1 if en else 0, "do": do, "threshold": th, "time": tm, "cmdprotect": 1 if cp else 0}


def load_opts(config) -> dict:
    """Parse the opts JSON blob into the new nested structure, migrating the
    old flat format (and the old ban/kick/role/channel/vanity/botadd columns)
    the first time it's touched."""
    try:
        raw = json.loads(config["opts"] or "{}")
    except (ValueError, TypeError):
        raw = {}

    modules = raw.get("modules")
    if modules is None:
        modules = {}
        old = raw  # legacy flat dict: {"ban": {"threshold":..}, "kick": {...}, ...}

        def seed(key: str, enabled_col, old_key: str) -> dict:
            d = _default_module(key)
            if enabled_col is not None:
                d["enabled"] = 1 if enabled_col else 0
            o = old.get(old_key)
            if isinstance(o, dict):
                if "threshold" in o:
                    d["threshold"] = o["threshold"]
                if "time" in o:
                    d["time"] = o["time"]
                if "do" in o and o["do"] in PUNISHMENTS:
                    d["do"] = o["do"]
            return d

        try:
            col_ban = config["ban"]
        except (KeyError, IndexError):
            col_ban = None
        try:
            col_kick = config["kick"]
        except (KeyError, IndexError):
            col_kick = None
        try:
            col_role = config["role"]
        except (KeyError, IndexError):
            col_role = None
        try:
            col_channel = config["channel"]
        except (KeyError, IndexError):
            col_channel = None
        try:
            col_vanity = config["vanity"]
        except (KeyError, IndexError):
            col_vanity = None
        try:
            col_botadd = config["botadd"]
        except (KeyError, IndexError):
            col_botadd = None

        modules["ban"] = seed("ban", col_ban, "ban")
        modules["kick"] = seed("kick", col_kick, "kick")
        for k in ("channel_create", "channel_delete", "channel_update"):
            modules[k] = seed(k, col_channel, "channel")
        for k in ("role_create", "role_delete", "role_update"):
            modules[k] = seed(k, col_role, "role")
        modules["vanity"] = seed("vanity", col_vanity, "vanity")
        modules["botadd"] = seed("botadd", col_botadd, "botadd")

    out_modules = {}
    for key in MODULE_DEFS:
        base = _default_module(key)
        stored = modules.get(key)
        if isinstance(stored, dict):
            base.update(stored)
        out_modules[key] = base

    permguard_raw = raw.get("permguard") or {}
    permguard = {}
    for which in ("grant", "remove"):
        pg = {"perms": [], "do": "ban", "cmdprotect": 0}
        stored = permguard_raw.get(which)
        if isinstance(stored, dict):
            pg.update(stored)
        permguard[which] = pg

    dm_alerts = raw.get("dm_alerts", "owner_admins")
    if dm_alerts not in ("owner_admins", "owner", "off"):
        dm_alerts = "owner_admins"

    return {"modules": out_modules, "permguard": permguard, "dm_alerts": dm_alerts}


async def save_opts(guild_id: int, opts: dict):
    await db.set_antinuke_config(guild_id, opts=json.dumps(opts))


async def member_can_manage(guild: discord.Guild, member: discord.Member) -> bool:
    if member.guild_permissions.administrator or member.id == guild.owner_id:
        return True
    return await db.guard_is_admin(guild.id, member.id, "antinuke")


async def _can_manage(ctx: commands.Context) -> bool:
    """Server admins and members added with `antinuke admin add` can run antinuke commands."""
    if await member_can_manage(ctx.guild, ctx.author):
        return True
    raise commands.MissingPermissions(["administrator"])


def antinuke_manager():
    return commands.check(_can_manage)


def get_opts(config, module: str) -> dict:
    """Back-compat shim used by nothing else in this file anymore, kept in
    case another cog imports it."""
    opts = load_opts(config)
    return opts["modules"].get(module, _default_module("ban"))


# ============================================================
# UI: modals
# ============================================================

class ModuleEditModal(discord.ui.Modal):
    def __init__(self, cog: "AntiNuke", guild_id: int, key: str, mod: dict, category: str):
        defn = MODULE_DEFS[key]
        super().__init__(title="Configure Module")
        self.cog = cog
        self.guild_id = guild_id
        self.key = key
        self.category = category
        rate_desc = defn[3]

        self.enabled = discord.ui.Checkbox(default=bool(mod["enabled"]))
        self.add_item(discord.ui.Label(
            text="Enabled", description="Checked means active. Unchecking disables this module",
            component=self.enabled,
        ))

        self.punishment = discord.ui.RadioGroup(options=[
            discord.RadioGroupOption(label=PUNISH_LABELS[p], value=p, description=PUNISH_DESCS[p],
                                      default=(mod["do"] == p))
            for p in PUNISHMENTS
        ])
        self.add_item(discord.ui.Label(text="Punishment", component=self.punishment))

        self.threshold = discord.ui.TextInput(default=str(mod["threshold"]), max_length=3)
        self.add_item(discord.ui.Label(
            text="Threshold (actions)",
            description=f"How many {rate_desc} events within the window below before punishing",
            component=self.threshold,
        ))

        self.window = discord.ui.TextInput(default=str(mod["time"]), max_length=2)
        self.add_item(discord.ui.Label(
            text="Time Window (seconds: 3-60)",
            description="How many seconds the events are counted over. Must be 3-60.",
            component=self.window,
        ))

        self.cmdprotect = discord.ui.Checkbox(default=bool(mod["cmdprotect"]))
        self.add_item(discord.ui.Label(
            text="Command Protection", description="Bot commands count toward protection",
            component=self.cmdprotect,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        try:
            threshold = max(1, min(int(self.threshold.value), 100))
        except ValueError:
            threshold = MODULE_DEFS[self.key][6]
        try:
            window = max(3, min(int(self.window.value), 60))
        except ValueError:
            window = MODULE_DEFS[self.key][7]

        config = await db.get_antinuke_config(self.guild_id)
        opts = load_opts(config)
        opts["modules"][self.key] = {
            "enabled": 1 if self.enabled.value else 0,
            "do": self.punishment.value or "strip",
            "threshold": threshold,
            "time": window,
            "cmdprotect": 1 if self.cmdprotect.value else 0,
        }
        await save_opts(self.guild_id, opts)

        view = CategoryView(self.cog, interaction.guild, self.category, opts, config["enabled"])
        await interaction.response.edit_message(view=view)


class PermGuardEditModal(discord.ui.Modal):
    def __init__(self, cog: "AntiNuke", guild_id: int, which: str, pg: dict):
        super().__init__(title="Configure Permissions")
        self.cog = cog
        self.guild_id = guild_id
        self.which = which

        self.perms = discord.ui.CheckboxGroup(required=False, options=[
            discord.CheckboxGroupOption(label=lbl, value=key, description=desc, default=(key in pg["perms"]))
            for key, lbl, desc in PROTECTED_PERMS
        ])
        self.add_item(discord.ui.Label(text="Protected Permissions", component=self.perms))

        self.punishment = discord.ui.RadioGroup(options=[
            discord.RadioGroupOption(label=PUNISH_LABELS[p], value=p, description=PUNISH_DESCS[p],
                                      default=(pg["do"] == p))
            for p in PUNISHMENTS
        ])
        self.add_item(discord.ui.Label(text="Permissions antinuke watches for", component=self.punishment))

        self.cmdprotect = discord.ui.Checkbox(default=bool(pg["cmdprotect"]))
        self.add_item(discord.ui.Label(
            text="Command Protection", description="Bot commands are blocked for these permissions",
            component=self.cmdprotect,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        config = await db.get_antinuke_config(self.guild_id)
        opts = load_opts(config)
        opts["permguard"][self.which] = {
            "perms": list(self.perms.values),
            "do": self.punishment.value or "ban",
            "cmdprotect": 1 if self.cmdprotect.value else 0,
        }
        await save_opts(self.guild_id, opts)

        view = PermGuardView(self.cog, interaction.guild, opts)
        await interaction.response.edit_message(view=view)


class SystemStatusModal(discord.ui.Modal):
    def __init__(self, cog: "AntiNuke", guild_id: int, enabled: bool):
        super().__init__(title="System & Logging")
        self.cog = cog
        self.guild_id = guild_id
        self.enabled = discord.ui.Checkbox(default=enabled)
        self.add_item(discord.ui.Label(
            text="Antinuke Enabled", description="Checked means active. Unchecking disables antinuke",
            component=self.enabled,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        await db.set_antinuke_config(self.guild_id, enabled=1 if self.enabled.value else 0)
        config = await db.get_antinuke_config(self.guild_id)
        opts = load_opts(config)
        view = SystemView(self.cog, interaction.guild, config, opts)
        await interaction.response.edit_message(view=view)


class DMAlertsModal(discord.ui.Modal):
    OPTIONS = (("owner_admins", "Owner & Admins"), ("owner", "Owner only"), ("off", "Off"))

    def __init__(self, cog: "AntiNuke", guild_id: int, current: str):
        super().__init__(title="DM Alerts")
        self.cog = cog
        self.guild_id = guild_id
        self.choice = discord.ui.RadioGroup(options=[
            discord.RadioGroupOption(label=lbl, value=val, default=(val == current))
            for val, lbl in self.OPTIONS
        ])
        self.add_item(discord.ui.Label(text="DM Alerts", component=self.choice))

    async def on_submit(self, interaction: discord.Interaction):
        config = await db.get_antinuke_config(self.guild_id)
        opts = load_opts(config)
        opts["dm_alerts"] = self.choice.value or "owner_admins"
        await save_opts(self.guild_id, opts)
        view = SystemView(self.cog, interaction.guild, config, opts)
        await interaction.response.edit_message(view=view)


class LogChannelModal(discord.ui.Modal):
    def __init__(self, cog: "AntiNuke", guild_id: int, current_id: Optional[int]):
        super().__init__(title="Log Channel")
        self.cog = cog
        self.guild_id = guild_id
        self.select = discord.ui.ChannelSelect(
            placeholder="Make a selection",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            required=False,
            default_values=[discord.Object(id=current_id, type=discord.TextChannel)] if current_id else [],
        )
        self.add_item(discord.ui.Label(
            text="Log Channel", description="Channel for antinuke alerts and logs", component=self.select,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        values = self.select.values
        await db.set_antinuke_config(self.guild_id, log_channel_id=values[0].id if values else None)
        config = await db.get_antinuke_config(self.guild_id)
        opts = load_opts(config)
        view = SystemView(self.cog, interaction.guild, config, opts)
        await interaction.response.edit_message(view=view)


# ============================================================
# UI: views (Components V2)
# ============================================================

class BaseAntinukeView(discord.ui.LayoutView):
    def __init__(self, cog: "AntiNuke"):
        super().__init__(timeout=300)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return False
        if await member_can_manage(interaction.guild, interaction.user):
            return True
        await interaction.response.send_message("You don't have permission to manage antinuke.", ephemeral=True)
        return False


def _module_row(key: str) -> tuple[str, dict]:
    _, label, desc, *_ = MODULE_DEFS[key]
    return label, desc


class CategoryView(BaseAntinukeView):
    def __init__(self, cog: "AntiNuke", guild: discord.Guild, category: str, opts: dict, antinuke_enabled: int):
        super().__init__(cog)
        icon, title, desc = CATEGORY_INFO[category]
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay(f"{icon} **{title}**\n{desc}"))
        container.add_item(discord.ui.Separator())
        keys = [k for k, v in MODULE_DEFS.items() if v[0] == category]
        for key in keys:
            label, desc_ = _module_row(key)
            mod = opts["modules"][key]
            status = (f"{PUNISH_LABELS[mod['do']]} · {mod['threshold']}/{mod['time']}s"
                      if mod["enabled"] else "Disabled")
            text = discord.ui.TextDisplay(f"**{label}**\n{desc_}\n{status}")
            btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

            async def _open(interaction: discord.Interaction, k=key):
                config = await db.get_antinuke_config(interaction.guild.id)
                fresh = load_opts(config)
                modal = ModuleEditModal(self.cog, interaction.guild.id, k, fresh["modules"][k], category)
                await interaction.response.send_modal(modal)

            btn.callback = _open
            container.add_item(discord.ui.Section(text, accessory=btn))
        self.add_item(container)

        back = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary)

        async def _back(interaction: discord.Interaction):
            config = await db.get_antinuke_config(interaction.guild.id)
            fresh = load_opts(config)
            view = OverviewView(self.cog, interaction.guild, fresh, config["enabled"])
            await interaction.response.edit_message(view=view)

        back.callback = _back
        row = discord.ui.ActionRow()
        row.add_item(back)
        self.add_item(row)


class PermGuardView(BaseAntinukeView):
    def __init__(self, cog: "AntiNuke", guild: discord.Guild, opts: dict):
        super().__init__(cog)
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay(
            "🔒 **Permission Guard**\nGuard dangerous Discord permissions when members grant or remove them"
        ))
        container.add_item(discord.ui.Separator())
        for which, label in (("grant", "Grant Protection"), ("remove", "Remove Protection")):
            pg = opts["permguard"][which]
            status = (", ".join(PERM_LABELS.get(p, p) for p in pg["perms"]) if pg["perms"] else "None")
            text = discord.ui.TextDisplay(f"**{label}**\n{status}")
            btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

            async def _open(interaction: discord.Interaction, w=which):
                config = await db.get_antinuke_config(interaction.guild.id)
                fresh = load_opts(config)
                modal = PermGuardEditModal(self.cog, interaction.guild.id, w, fresh["permguard"][w])
                await interaction.response.send_modal(modal)

            btn.callback = _open
            container.add_item(discord.ui.Section(text, accessory=btn))
        self.add_item(container)

        back = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary)

        async def _back(interaction: discord.Interaction):
            config = await db.get_antinuke_config(interaction.guild.id)
            fresh = load_opts(config)
            view = OverviewView(self.cog, interaction.guild, fresh, config["enabled"])
            await interaction.response.edit_message(view=view)

        back.callback = _back
        row = discord.ui.ActionRow()
        row.add_item(back)
        self.add_item(row)


class SystemView(BaseAntinukeView):
    def __init__(self, cog: "AntiNuke", guild: discord.Guild, config, opts: dict):
        super().__init__(cog)
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay(
            "☁️ **System & Logging**\nConfigure antinuke status, logging channel, and DM alerts"
        ))
        container.add_item(discord.ui.Separator())

        status_text = discord.ui.TextDisplay(f"**Status**\n{'Enabled' if config['enabled'] else 'Disabled'}")
        status_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_status(interaction: discord.Interaction):
            fresh = await db.get_antinuke_config(interaction.guild.id)
            await interaction.response.send_modal(SystemStatusModal(self.cog, interaction.guild.id, bool(fresh["enabled"])))

        status_btn.callback = _edit_status
        container.add_item(discord.ui.Section(status_text, accessory=status_btn))

        logch = f"<#{config['log_channel_id']}>" if config["log_channel_id"] else "None"
        log_text = discord.ui.TextDisplay(f"**Log Channel**\n{logch}")
        log_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_log(interaction: discord.Interaction):
            fresh = await db.get_antinuke_config(interaction.guild.id)
            await interaction.response.send_modal(LogChannelModal(self.cog, interaction.guild.id, fresh["log_channel_id"]))

        log_btn.callback = _edit_log
        container.add_item(discord.ui.Section(log_text, accessory=log_btn))

        dm_labels = {"owner_admins": "Owner & Admins", "owner": "Owner only", "off": "Off"}
        dm_text = discord.ui.TextDisplay(f"**DM Alerts**\n{dm_labels[opts['dm_alerts']]}")
        dm_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary)

        async def _edit_dm(interaction: discord.Interaction):
            fresh_config = await db.get_antinuke_config(interaction.guild.id)
            fresh_opts = load_opts(fresh_config)
            await interaction.response.send_modal(DMAlertsModal(self.cog, interaction.guild.id, fresh_opts["dm_alerts"]))

        dm_btn.callback = _edit_dm
        container.add_item(discord.ui.Section(dm_text, accessory=dm_btn))

        self.add_item(container)

        back = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary)

        async def _back(interaction: discord.Interaction):
            fresh_config = await db.get_antinuke_config(interaction.guild.id)
            fresh_opts = load_opts(fresh_config)
            view = OverviewView(self.cog, interaction.guild, fresh_opts, fresh_config["enabled"])
            await interaction.response.edit_message(view=view)

        back.callback = _back
        row = discord.ui.ActionRow()
        row.add_item(back)
        self.add_item(row)


class OverviewView(BaseAntinukeView):
    def __init__(self, cog: "AntiNuke", guild: discord.Guild, opts: dict, enabled: int):
        super().__init__(cog)
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay(
            f"🛡️ **Antinuke Configuration**\nAnti-nuke protection is currently "
            f"**{'Enabled' if enabled else 'Disabled'}**"
        ))
        container.add_item(discord.ui.Separator())

        rows = [
            ("system", "☁️ System & Logging", "Antinuke status, log channel, and DM alerts"),
            ("member", "🛡️ Member Defense", "Mass bans, kicks, timeouts, mutes, and prunes"),
            ("structure", "🗂️ Server Structure", "Channels, roles, emoji, and invite deletion"),
            ("integrations", "🤖 Integrations & Access", "Bots, vanity, webhooks, and external apps"),
            ("permguard", "🔒 Permission Guard", "Dangerous permission grants and removals"),
        ]
        for dest, label, desc in rows:
            text = discord.ui.TextDisplay(f"**{label}**\n{desc}")
            btn = discord.ui.Button(label="Open", style=discord.ButtonStyle.secondary)

            async def _open(interaction: discord.Interaction, d=dest):
                fresh_config = await db.get_antinuke_config(interaction.guild.id)
                fresh_opts = load_opts(fresh_config)
                if d == "system":
                    view = SystemView(self.cog, interaction.guild, fresh_config, fresh_opts)
                elif d == "permguard":
                    view = PermGuardView(self.cog, interaction.guild, fresh_opts)
                else:
                    view = CategoryView(self.cog, interaction.guild, d, fresh_opts, fresh_config["enabled"])
                await interaction.response.edit_message(view=view)

            btn.callback = _open
            container.add_item(discord.ui.Section(text, accessory=btn))
        self.add_item(container)

        toggle = discord.ui.Button(
            label="Disable" if enabled else "Enable",
            style=discord.ButtonStyle.danger if enabled else discord.ButtonStyle.success,
        )

        async def _toggle(interaction: discord.Interaction):
            fresh_config = await db.get_antinuke_config(interaction.guild.id)
            new = 0 if fresh_config["enabled"] else 1
            await db.set_antinuke_config(interaction.guild.id, enabled=new)
            fresh_opts = load_opts(await db.get_antinuke_config(interaction.guild.id))
            view = OverviewView(self.cog, interaction.guild, fresh_opts, new)
            await interaction.response.edit_message(view=view)

        toggle.callback = _toggle
        row = discord.ui.ActionRow()
        row.add_item(toggle)
        self.add_item(row)


# ============================================================
# the cog
# ============================================================

class AntiNuke(commands.Cog):
    """Watches the audit log for destructive actions and punishes whoever did
    it, unless they're whitelisted or the server owner. Each module has its own
    threshold, time window and punishment."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (guild_id, user_id, module) -> deque of timestamps
        self.counters: dict[tuple, deque] = defaultdict(deque)

    # ---------- helpers ----------

    async def is_protected(self, guild: discord.Guild, user: discord.abc.User, cmdprotect: bool = False) -> bool:
        """True if this user should be PUNISHED for a dangerous action, i.e.
        they are NOT the owner, NOT whitelisted, and (unless cmdprotect is on
        for this module) not the bot itself."""
        if user.id == guild.owner_id:
            return False
        if user.id == self.bot.user.id and not cmdprotect:
            return False
        if await db.antinuke_is_whitelisted(guild.id, user.id):
            return False
        return True

    def _hit(self, guild_id: int, user_id: int, module: str, window: int) -> int:
        now = time.time()
        q = self.counters[(guild_id, user_id, module)]
        q.append(now)
        while q and now - q[0] > window:
            q.popleft()
        return len(q)

    async def _log(self, guild: discord.Guild, config, embed: discord.Embed):
        if not config["log_channel_id"]:
            return
        channel = guild.get_channel(config["log_channel_id"])
        if channel:
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                pass

    async def _dm_alert(self, guild: discord.Guild, opts: dict, embed: discord.Embed):
        mode = opts.get("dm_alerts", "owner_admins")
        if mode == "off":
            return
        targets: dict[int, discord.Member] = {}
        owner = guild.owner
        if owner is None and guild.owner_id:
            try:
                owner = await guild.fetch_member(guild.owner_id)
            except discord.HTTPException:
                owner = None
        if owner:
            targets[owner.id] = owner
        if mode == "owner_admins":
            try:
                admin_ids = await db.guard_admin_list(guild.id, "antinuke")
            except Exception:
                admin_ids = []
            for aid in admin_ids:
                m = guild.get_member(aid)
                if m:
                    targets[m.id] = m
        for m in targets.values():
            try:
                await m.send(embed=embed)
            except discord.HTTPException:
                pass

    async def punish(self, guild: discord.Guild, user: discord.abc.User, reason: str, mode: str = "strip"):
        config = await db.get_antinuke_config(guild.id)
        opts = load_opts(config)
        done = []
        member = guild.get_member(user.id)
        if member is None:
            try:
                member = await guild.fetch_member(user.id)
            except discord.HTTPException:
                member = None
        if mode in ("ban", "strip", "timeout") and member:
            try:
                roles = [r for r in member.roles if not r.is_default() and not r.managed and r < guild.me.top_role]
                if roles:
                    await member.remove_roles(*roles, reason=f"Antinuke: {reason}")
                    done.append("stripped roles")
            except discord.HTTPException:
                pass
        if mode == "ban":
            try:
                await guild.ban(user, reason=f"Antinuke: {reason}", delete_message_seconds=0)
                done.append("banned")
            except discord.HTTPException:
                pass
        elif mode == "kick" and member:
            try:
                await guild.kick(user, reason=f"Antinuke: {reason}")
                done.append("kicked")
            except discord.HTTPException:
                pass
        elif mode == "timeout" and member:
            try:
                await member.timeout(discord.utils.utcnow() + datetime.timedelta(days=3), reason=f"Antinuke: {reason}")
                done.append("timed out 3d")
            except discord.HTTPException:
                pass

        embed = discord.Embed(
            title="🛡️ Antinuke Triggered",
            description=(
                f"**User:** {user} (`{user.id}`)\n**Action:** {reason}\n"
                f"**Response:** {', '.join(done) or 'nothing (missing permissions?)'}"
            ),
            color=discord.Color.red(),
        )
        await self._log(guild, config, embed)
        await self._dm_alert(guild, opts, embed)

    async def _trip_module(self, guild, opts, key: str, user, reason: str) -> bool:
        mod = opts["modules"][key]
        if not mod["enabled"]:
            return False
        if not await self.is_protected(guild, user, cmdprotect=bool(mod["cmdprotect"])):
            return False
        count = self._hit(guild.id, user.id, key, max(1, int(mod["time"])))
        if count >= int(mod["threshold"]):
            self.counters[(guild.id, user.id, key)].clear()
            await self.punish(guild, user, reason, mod["do"])
            return True
        return False

    # ---------- snapshots (for restore) ----------

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        try:
            data = {
                "type": channel.type.value,
                "category_id": channel.category_id,
                "position": channel.position,
                "overwrites": [
                    [t.id, isinstance(t, discord.Role), ow.pair()[0].value, ow.pair()[1].value]
                    for t, ow in channel.overwrites.items()
                ],
                "topic": getattr(channel, "topic", None),
                "nsfw": getattr(channel, "nsfw", False),
                "slowmode": getattr(channel, "slowmode_delay", 0),
                "bitrate": getattr(channel, "bitrate", None),
                "user_limit": getattr(channel, "user_limit", None),
            }
            await db.snapshot_add(channel.guild.id, "channel", channel.name, json.dumps(data))
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        try:
            data = {
                "color": role.color.value,
                "permissions": role.permissions.value,
                "hoist": role.hoist,
                "mentionable": role.mentionable,
                "position": role.position,
            }
            if not role.managed:
                await db.snapshot_add(role.guild.id, "role", role.name, json.dumps(data))
        except Exception:
            pass

    # ---------- webhook spam ----------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or not message.webhook_id:
            return
        config = await db.get_antinuke_config(message.guild.id)
        if not config["enabled"]:
            return
        opts = load_opts(config)
        mod = opts["modules"]["webhook_spam"]
        if not mod["enabled"]:
            return
        key = f"webhook:{message.webhook_id}"
        count = self._hit(message.guild.id, 0, key, max(1, int(mod["time"])))
        if count < int(mod["threshold"]):
            return
        self.counters[(message.guild.id, 0, key)].clear()
        try:
            webhooks = await message.channel.webhooks()
            for wh in webhooks:
                if wh.id == message.webhook_id:
                    await wh.delete(reason="Antinuke: webhook spam")
                    break
        except discord.HTTPException:
            pass
        embed = discord.Embed(
            title="🛡️ Antinuke Triggered",
            description=f"Webhook spam detected in {message.channel.mention}; webhook deleted.",
            color=discord.Color.red(),
        )
        await self._log(message.guild, config, embed)
        await self._dm_alert(message.guild, opts, embed)

    # ---------- commands ----------

    @commands.hybrid_group(name="antinuke", aliases=["an"], invoke_without_command=True)
    @antinuke_manager()
    async def antinuke(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    async def _send_settings(self, ctx: commands.Context):
        config = await db.get_antinuke_config(ctx.guild.id)
        opts = load_opts(config)
        embed = discord.Embed(title="Antinuke Configuration", color=discord.Color.blurple())
        embed.add_field(name="Enabled", value="✅" if config["enabled"] else "❌")
        logch = f"<#{config['log_channel_id']}>" if config["log_channel_id"] else "not set"
        embed.add_field(name="Logs", value=logch)
        embed.add_field(name="DM alerts", value={"owner_admins": "Owner & Admins", "owner": "Owner only", "off": "Off"}[opts["dm_alerts"]])
        for category in CATEGORY_ORDER:
            keys = [k for k, v in MODULE_DEFS.items() if v[0] == category]
            lines = []
            for key in keys:
                mod = opts["modules"][key]
                label = MODULE_DEFS[key][1]
                status = f"{'✅' if mod['enabled'] else '❌'} {mod['threshold']}/{mod['time']}s → {PUNISH_LABELS[mod['do']]}"
                lines.append(f"**{label}**: {status}")
            embed.add_field(name=CATEGORY_INFO[category][1], value="\n".join(lines), inline=False)
        for which, label in (("grant", "Permission guard: grant"), ("remove", "Permission guard: remove")):
            pg = opts["permguard"][which]
            value = (", ".join(PERM_LABELS.get(p, p) for p in pg["perms"]) + f" → {PUNISH_LABELS[pg['do']]}") if pg["perms"] else "not configured"
            embed.add_field(name=label, value=value, inline=False)
        await ctx.send(embed=embed)

    @antinuke.command(
        name="edit", aliases=["setup"],
        description="configure any protection module or set up anti-nuke",
        extras={"order": 1, "example": "antinuke edit ban on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"},
    )
    @antinuke_manager()
    @app_commands.describe(module="ban, kick, role, channel, botadd, vanity or all (omit to open the settings menu)",
                           state="on or off", threshold="Actions allowed in the window",
                           seconds="Time window", punishment="ban, kick, strip or timeout")
    async def antinuke_edit(self, ctx, module: Optional[str] = None, state: str = "on",
                            threshold: Optional[int] = None, seconds: Optional[int] = None,
                            punishment: Optional[str] = None):
        """Opens the interactive settings menu when run alone; otherwise edits
        one legacy module keyword via text (kept for scripts/automation)."""
        if module is None:
            config = await db.get_antinuke_config(ctx.guild.id)
            opts = load_opts(config)
            view = OverviewView(self, ctx.guild, opts, config["enabled"])
            return await ctx.send(view=view)

        module = module.lower()
        legacy_map = {
            "ban": ["ban"], "kick": ["kick"], "vanity": ["vanity"], "botadd": ["botadd"],
            "role": ["role_create", "role_delete", "role_update"],
            "channel": ["channel_create", "channel_delete", "channel_update"],
            "all": list(MODULE_DEFS),
        }
        if module not in legacy_map:
            return await ctx.send(f"Module must be one of: {', '.join(k for k in legacy_map if k != 'all')}, all.")
        for key in legacy_map[module]:
            await self._set_module(ctx, key, state, threshold, seconds, punishment, announce=(len(legacy_map[module]) == 1))
        if len(legacy_map[module]) > 1:
            await ctx.send(f"Updated {len(legacy_map[module])} module(s). Use `antinuke edit` with no arguments for the full menu.")

    @antinuke.command(
        name="toggle", description="enable or disable the anti-nuke system",
        extras={"order": 3, "example": "antinuke toggle", "perms": "Server Owner, Administrator, Antinuke Admin"},
    )
    @antinuke_manager()
    async def antinuke_toggle(self, ctx):
        config = await db.get_antinuke_config(ctx.guild.id)
        new = 0 if config["enabled"] else 1
        await db.set_antinuke_config(ctx.guild.id, enabled=new)
        await ctx.send(f"🛡️ Antinuke **{'enabled' if new else 'disabled'}**.")

    @antinuke.command(
        name="whitelisted", description="shows all antinuke owners, admins, whitelisted users, and bots",
        extras={"order": 10, "example": "antinuke whitelisted", "perms": "Server Owner, Administrator, Antinuke Admin"},
    )
    @antinuke_manager()
    async def antinuke_whitelisted(self, ctx):
        wl = await db.antinuke_whitelist_list(ctx.guild.id)
        admins = await db.guard_admin_list(ctx.guild.id, "antinuke")
        bots = [m for m in ctx.guild.members if m.bot and m.id in wl]
        embed = discord.Embed(title="Antinuke bypass list", color=discord.Color.blurple())
        embed.add_field(name="Owner", value=f"<@{ctx.guild.owner_id}>", inline=False)
        embed.add_field(name="Admins", value=", ".join(f"<@{i}>" for i in admins) or "none", inline=False)
        embed.add_field(name="Whitelisted users", value=", ".join(f"<@{i}>" for i in wl if i not in {b.id for b in bots}) or "none", inline=False)
        embed.add_field(name="Whitelisted bots", value=", ".join(b.mention for b in bots) or "none", inline=False)
        await ctx.send(embed=embed)

    @antinuke.command(name="settings", aliases=['config'], description="shows current protection toggles, thresholds & punishments", extras={"order": 9, "example": "antinuke settings", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    async def antinuke_settings(self, ctx: commands.Context):
        await self._send_settings(ctx)

    @antinuke.command(name="enable", aliases=['on'], hidden=True, description="enable antinuke", extras={"order": 90, "example": "antinuke enable", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    async def antinuke_enable(self, ctx: commands.Context):
        await db.set_antinuke_config(ctx.guild.id, enabled=1)
        await ctx.send("🛡️ Antinuke enabled.")

    @antinuke.command(name="disable", aliases=['off'], hidden=True, description="disable antinuke", extras={"order": 91, "example": "antinuke disable", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    async def antinuke_disable(self, ctx: commands.Context):
        await db.set_antinuke_config(ctx.guild.id, enabled=0)
        await ctx.send("Antinuke disabled.")

    @antinuke.command(name="logging", aliases=['logs', 'log'], description="set or remove the antinuke log channel", extras={"order": 4, "example": "antinuke logging #logs", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(channel="Channel where antinuke actions get logged (omit to clear)")
    async def antinuke_logs(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        await db.set_antinuke_config(ctx.guild.id, log_channel_id=channel.id if channel else None)
        await ctx.send(f"Antinuke logs → {channel.mention}." if channel else "Antinuke logging cleared.")

    async def _set_module(self, ctx, key: str, state: str,
                          threshold: Optional[int], seconds: Optional[int], punishment: Optional[str],
                          announce: bool = True):
        config = await db.get_antinuke_config(ctx.guild.id)
        opts = load_opts(config)
        mod = opts["modules"][key]
        mod["enabled"] = 1 if is_on(state) else 0
        if threshold is not None:
            mod["threshold"] = max(1, min(threshold, 100))
        if seconds is not None:
            mod["time"] = max(3, min(seconds, 60))
        if punishment is not None:
            if punishment.lower() not in PUNISHMENTS:
                if announce:
                    await ctx.send(f"Punishment must be one of: {', '.join(PUNISHMENTS)}.")
                return
            mod["do"] = punishment.lower()
        opts["modules"][key] = mod
        await save_opts(ctx.guild.id, opts)
        if announce:
            label = MODULE_DEFS[key][1]
            await ctx.send(
                f"{label}: **{'on' if mod['enabled'] else 'off'}** "
                f"({mod['threshold']} per {mod['time']}s → {PUNISH_LABELS[mod['do']]})"
            )

    @antinuke.command(name="permissions", aliases=['permguard', 'guard'], description="Guard dangerous Discord permissions when members grant or remove them", extras={"order": 2, "example": "antinuke permissions on", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off")
    async def antinuke_permissions(self, ctx, state: str):
        config = await db.get_antinuke_config(ctx.guild.id)
        opts = load_opts(config)
        on = is_on(state)
        for which in ("grant", "remove"):
            opts["permguard"][which]["perms"] = [k for k, _, _ in PROTECTED_PERMS] if on else []
        await save_opts(ctx.guild.id, opts)
        await ctx.send(
            f"Permission guard: **{'on' if on else 'off'}** — giving or removing roles with dangerous "
            f"permissions is {'now watched' if on else 'no longer watched'} for non-whitelisted users. "
            f"Use `antinuke edit` for the full per-permission menu."
        )

    @antinuke.command(name="reset", description="completely resets the entire antinuke system to default state", extras={"order": 11, "example": "antinuke reset", "perms": "Administrator"})
    @commands.has_permissions(administrator=True)
    async def antinuke_reset(self, ctx):
        await db.reset_antinuke(ctx.guild.id)
        await ctx.send("Antinuke settings reset to defaults.")

    # ---- admins ----

    @antinuke.group(name="admin", invoke_without_command=True, description="allows users to manage protection settings", extras={"order": 7, "example": "antinuke admin add @user", "perms": "Server Owner"})
    @antinuke_manager()
    async def antinuke_admin(self, ctx):
        ids = await db.guard_admin_list(ctx.guild.id, "antinuke")
        await ctx.send("Antinuke admins: " + (", ".join(f"<@{i}>" for i in ids) if ids else "none"))

    @antinuke_admin.command(name="add")
    async def antinuke_admin_add(self, ctx, member: discord.Member):
        if ctx.author.id != ctx.guild.owner_id:
            return await ctx.send("Only the server owner can add antinuke admins.")
        await db.guard_admin_add(ctx.guild.id, member.id, "antinuke")
        await ctx.send(f"{member.mention} can now manage antinuke.")

    @antinuke_admin.command(name="remove")
    async def antinuke_admin_remove(self, ctx, member: discord.Member):
        if ctx.author.id != ctx.guild.owner_id:
            return await ctx.send("Only the server owner can remove antinuke admins.")
        await db.guard_admin_remove(ctx.guild.id, member.id, "antinuke")
        await ctx.send(f"{member.mention} is no longer an antinuke admin.")

    @antinuke.command(name="unadmin", description="prevents an admin from managing protection settings", extras={"order": 8, "example": "antinuke unadmin @user", "perms": "Server Owner"})
    async def antinuke_unadmin(self, ctx, member: discord.Member):
        await ctx.invoke(self.antinuke_admin_remove, member=member)

    # ---- whitelist ----

    @antinuke.group(name="whitelist", aliases=["wl"], invoke_without_command=True, description="allows users to bypass the antinuke system", extras={"order": 5, "example": "antinuke whitelist add @user", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    async def antinuke_whitelist(self, ctx):
        await ctx.invoke(self.antinuke_whitelist_list)

    @antinuke_whitelist.command(name="add")
    @antinuke_manager()
    @app_commands.describe(member="Member to exempt from antinuke")
    async def antinuke_whitelist_add(self, ctx, member: discord.Member):
        await db.antinuke_whitelist_add(ctx.guild.id, member.id)
        await ctx.send(f"{member.mention} is now whitelisted from antinuke.")

    @antinuke_whitelist.command(name="remove")
    @antinuke_manager()
    @app_commands.describe(member="Member to remove from the whitelist")
    async def antinuke_whitelist_remove(self, ctx, member: discord.Member):
        await db.antinuke_whitelist_remove(ctx.guild.id, member.id)
        await ctx.send(f"{member.mention} removed from the antinuke whitelist.")

    @antinuke_whitelist.command(name="list")
    @antinuke_manager()
    async def antinuke_whitelist_list(self, ctx):
        ids = await db.antinuke_whitelist_list(ctx.guild.id)
        if not ids:
            return await ctx.send("No one is whitelisted.")
        await ctx.send("\n".join(f"<@{i}>" for i in ids))

    @antinuke.command(name="unwhitelist", aliases=['uwl'], description="prevents a user from bypassing the antinuke system", extras={"order": 6, "example": "antinuke unwhitelist @user", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    async def antinuke_uwl(self, ctx, member: discord.Member):
        await ctx.invoke(self.antinuke_whitelist_remove, member=member)

    # ---- restore ----

    @antinuke.group(name="restore", invoke_without_command=True, description="restore channels and roles deleted during a raid", extras={"order": 12, "example": "antinuke restore run all", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    async def antinuke_restore(self, ctx):
        rows = await db.snapshot_list(ctx.guild.id)
        if not rows:
            return await ctx.send("Nothing to restore.")
        lines = [f"`{r['id']}` {r['kind']} **{r['name']}** — <t:{r['created_at']}:R>" for r in rows[:20]]
        await ctx.send("Recently deleted:\n" + "\n".join(lines) + "\nUse `antinuke restore run <id|all>`.")

    @antinuke_restore.command(name="run", description="Recreate a deleted channel/role by snapshot id, or 'all'.")
    @antinuke_manager()
    async def antinuke_restore_run(self, ctx, target: str):
        rows = await db.snapshot_list(ctx.guild.id)
        if target.lower() != "all":
            if not target.isdigit():
                return await ctx.send("Give a snapshot id or `all`.")
            rows = [r for r in rows if r["id"] == int(target)]
        if not rows:
            return await ctx.send("No matching snapshot.")
        done = failed = 0
        async with ctx.typing():
            for r in reversed(rows):  # oldest first so roles come before channels that use them
                try:
                    await self._restore_one(ctx.guild, r)
                    await db.snapshot_delete(r["id"])
                    done += 1
                except (discord.HTTPException, ValueError, KeyError):
                    failed += 1
        await ctx.send(f"Restored **{done}**, failed **{failed}**.")

    async def _restore_one(self, guild: discord.Guild, row):
        data = json.loads(row["data"])
        if row["kind"] == "role":
            await guild.create_role(
                name=row["name"],
                colour=discord.Colour(data["color"]),
                permissions=discord.Permissions(data["permissions"]),
                hoist=data["hoist"],
                mentionable=data["mentionable"],
                reason="Antinuke restore",
            )
            return
        ctype = discord.ChannelType(data["type"])
        overwrites = {}
        for tid, is_role, allow, deny in data["overwrites"]:
            target = guild.get_role(tid) if is_role else guild.get_member(tid)
            if target:
                overwrites[target] = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(allow), discord.Permissions(deny)
                )
        category = guild.get_channel(data["category_id"]) if data["category_id"] else None
        kwargs = dict(name=row["name"], overwrites=overwrites, reason="Antinuke restore")
        if ctype is discord.ChannelType.category:
            await guild.create_category(**kwargs)
        elif ctype is discord.ChannelType.voice:
            await guild.create_voice_channel(category=category, bitrate=min(data["bitrate"] or 64000, guild.bitrate_limit),
                                             user_limit=data["user_limit"] or 0, **kwargs)
        else:
            await guild.create_text_channel(category=category, topic=data["topic"], nsfw=data["nsfw"],
                                            slowmode_delay=data["slowmode"] or 0, **kwargs)

    # ---------- audit log listener ----------

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        try:
            await self._handle_entry(entry)
        except Exception as e:  # never let a listener crash
            print(f"[antinuke] error: {e!r}")

    async def _handle_entry(self, entry: discord.AuditLogEntry):
        guild = entry.guild
        if entry.user is None:
            return
        config = await db.get_antinuke_config(guild.id)
        if not config["enabled"]:
            return
        opts = load_opts(config)
        user = entry.user

        A = discord.AuditLogAction
        action = entry.action

        if action == A.ban:
            await self._trip_module(guild, opts, "ban", user, "Mass/unauthorized ban")

        elif action == A.kick:
            await self._trip_module(guild, opts, "kick", user, "Mass/unauthorized kick")

        elif action == A.member_update:
            after = entry.after
            if getattr(after, "timed_out_until", None):
                await self._trip_module(guild, opts, "timeout", user, "Mass/unauthorized timeout")
            if getattr(after, "mute", None) is True:
                await self._trip_module(guild, opts, "mute", user, "Mass/unauthorized server mute")

        elif action == A.member_prune:
            await self._trip_module(guild, opts, "prune", user, "Unauthorized member prune")

        elif action == A.channel_create:
            await self._trip_module(guild, opts, "channel_create", user, "Mass channel creation")

        elif action == A.channel_delete:
            await self._trip_module(guild, opts, "channel_delete", user, "Mass channel deletion")

        elif action == A.channel_update:
            await self._trip_module(guild, opts, "channel_update", user, "Unauthorized channel edit")

        elif action == A.role_create:
            await self._trip_module(guild, opts, "role_create", user, "Mass role creation")

        elif action == A.role_delete:
            await self._trip_module(guild, opts, "role_delete", user, "Mass role deletion")

        elif action == A.role_update:
            await self._guard_role_permissions(guild, opts, entry)
            await self._trip_module(guild, opts, "role_update", user, "Unauthorized role edit")

        elif action in (A.emoji_create, A.emoji_update, A.emoji_delete,
                        A.sticker_create, A.sticker_update, A.sticker_delete):
            await self._trip_module(guild, opts, "emoji", user, "Mass emoji/sticker change")

        elif action == A.invite_delete:
            await self._trip_module(guild, opts, "invite_delete", user, "Mass invite deletion")

        elif action == A.bot_add:
            punished = await self._trip_module(guild, opts, "botadd", user, "Unauthorized bot add")
            target = entry.target
            if punished and isinstance(target, (discord.Member, discord.User)):
                try:
                    await guild.kick(target, reason="Antinuke: unauthorized bot")
                except discord.HTTPException:
                    pass

        elif action == A.guild_update:
            before = getattr(entry.before, "vanity_url_code", None)
            after = getattr(entry.after, "vanity_url_code", None)
            if before != after:
                await self._trip_module(guild, opts, "vanity", user, "Unauthorized vanity URL change")

        elif action == A.webhook_create:
            await self._trip_module(guild, opts, "webhook", user, "Unauthorized webhook creation")

        elif action == A.integration_create:
            await self._trip_module(guild, opts, "external_apps", user, "Unauthorized external app install")

        elif action == A.member_role_update:
            await self._guard_member_role_grant(guild, opts, entry)

    async def _guard_role_permissions(self, guild, opts, entry):
        """Someone edited a role's own permission bitfield, adding or removing
        one of the permissions being watched by permission guard."""
        role = entry.target if isinstance(entry.target, discord.Role) else None
        before_perms = getattr(entry.before, "permissions", None)
        after_perms = getattr(entry.after, "permissions", None)
        if role is None or before_perms is None or after_perms is None:
            return
        granted = [p for p, _, _ in PROTECTED_PERMS if getattr(after_perms, p) and not getattr(before_perms, p)]
        removed = [p for p, _, _ in PROTECTED_PERMS if getattr(before_perms, p) and not getattr(after_perms, p)]

        grant_cfg = opts["permguard"]["grant"]
        hit = [p for p in granted if p in grant_cfg["perms"]]
        if hit and await self.is_protected(guild, entry.user, cmdprotect=bool(grant_cfg["cmdprotect"])):
            labels = ", ".join(PERM_LABELS.get(p, p) for p in hit)
            await self.punish(guild, entry.user, f"Granted protected permission(s) to a role: {labels}", grant_cfg["do"])

        remove_cfg = opts["permguard"]["remove"]
        hit = [p for p in removed if p in remove_cfg["perms"]]
        if hit and await self.is_protected(guild, entry.user, cmdprotect=bool(remove_cfg["cmdprotect"])):
            labels = ", ".join(PERM_LABELS.get(p, p) for p in hit)
            await self.punish(guild, entry.user, f"Removed protected permission(s) from a role: {labels}", remove_cfg["do"])

    async def _guard_member_role_grant(self, guild, opts, entry):
        """Someone gave a member a role that carries a protected permission."""
        grant_cfg = opts["permguard"]["grant"]
        if not grant_cfg["perms"]:
            return
        added = getattr(entry.after, "roles", None) or []
        bad_roles = []
        bad_perms = set()
        for r in added:
            role = guild.get_role(r.id)
            if not role:
                continue
            hit = [p for p in grant_cfg["perms"] if getattr(role.permissions, p, False)]
            if hit:
                bad_roles.append(role)
                bad_perms.update(hit)
        if not bad_roles:
            return
        target = entry.target
        member = guild.get_member(getattr(target, "id", 0))
        if member:
            try:
                await member.remove_roles(*bad_roles, reason="Antinuke: dangerous permissions granted")
            except discord.HTTPException:
                pass
        if await self.is_protected(guild, entry.user, cmdprotect=bool(grant_cfg["cmdprotect"])):
            labels = ", ".join(PERM_LABELS.get(p, p) for p in sorted(bad_perms))
            await self.punish(guild, entry.user, f"Granted a role with protected permission(s): {labels}", grant_cfg["do"])


async def setup(bot: commands.Bot):
    await bot.add_cog(AntiNuke(bot))
