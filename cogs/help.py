"""
Custom help menu: an overview embed with a category dropdown, a Search button
and optional Dashboard / Support link buttons (set DASHBOARD_URL / SUPPORT_URL).

    ,help                 -> overview + category dropdown
    ,help <command>       -> details for one command (works for subcommands too)
"""

import os

from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

DASHBOARD_URL = os.getenv("DASHBOARD_URL", "").strip()
SUPPORT_URL = os.getenv("SUPPORT_URL", "").strip()

EMBED_COLOR = 0x2B2D31
PER_PAGE = 12

# category -> (emoji, short description). Order = dropdown order.
CATEGORIES = {
    "Configuration": ("⚙️", "Server setup, automations, security"),
    "Engagement": ("🏆", "Activity, levels, giveaways, starboard"),
    "Embeds": ("🧩", "Custom messages, say, autoresponders"),
    "Moderation": ("🔨", "Infractions, kicks, bans, moderation tools"),
    "Utility": ("🛠️", "Tools, lookups, snipes, roles"),
    "Information": ("ℹ️", "Stats, user profiles, avatars, server info"),
    "Socials": ("👥", "Instagram/TikTok lookups, YouTube and Reddit feeds"),
    "Fun": ("🎮", "Games and interactions"),
    "Music": ("🎵", "Music player, queues, audio effects"),
}

# cog name -> category
COG_CATEGORY = {
    "Aliases": "Configuration",
    "AntiNuke": "Configuration",
    "AntiRaid": "Configuration",
    "Autorole": "Configuration",
    "Blacklist": "Configuration",
    "ContentFilter": "Configuration",
    "FakePermissions": "Configuration",
    "Filter": "Configuration",
    "Lockdown": "Configuration",
    "LoggingEvents": "Configuration",
    "Roles": "Configuration",
    "Tickets": "Configuration",
    "Vanity": "Configuration",
    "VoiceMaster": "Configuration",
    "Welcome": "Configuration",
    "Vault": "Configuration",
    "Settings": "Configuration",
    "Boosters": "Engagement",
    "Giveaways": "Engagement",
    "Levels": "Engagement",
    "Community": "Engagement",
    "Moderation": "Moderation",
    "ModerationExtended": "Moderation",
    "ModerationPlus": "Moderation",
    "ModerationCases": "Moderation",
    "AutoModNative": "Configuration",
    "Feeds": "Socials",
    "Roleplay": "Fun",
    "ServerTools": "Moderation",
    "Utility": "Utility",
    "Snipe": "Utility",
    "Core": "Utility",
    "Socials": "Socials",
    "Games": "Fun",
    "Music": "Music",
}

# individual commands that belong somewhere other than their cog's category
COMMAND_CATEGORY = {
    "starboard": "Engagement",
    "say": "Embeds",
    "autoresponder": "Embeds",
    "serverinfo": "Information",
    "userinfo": "Information",
    "avatar": "Information",
    "banner": "Information",
    "sav": "Information",
    "sbanner": "Information",
    "ping": "Information",
    "prefix": "Configuration",
    "customize": "Configuration",
    "reactionrole": "Configuration",
    "buttonrole": "Configuration",
    "bind": "Configuration",
    "setup": "Configuration",
    "setupmute": "Configuration",
    "log": "Configuration",
    "channel": "Configuration",
    "autothread": "Configuration",
}

POPULAR = ("antinuke", "voicemaster", "ticketpanel", "levels", "starboard", "vanity")


def category_of(command: commands.Command) -> str:
    if command.name in COMMAND_CATEGORY:
        return COMMAND_CATEGORY[command.name]
    return COG_CATEGORY.get(command.cog_name or "", "Utility")


def short_doc(command: commands.Command) -> str:
    text = (command.description or command.short_doc or command.help or "").strip()
    return text.split("\n")[0][:90] if text else "No description."


def count_with_subs(command: commands.Command) -> int:
    if isinstance(command, commands.Group):
        return 1 + sum(count_with_subs(c) for c in command.commands if not c.hidden)
    return 1


class SearchModal(discord.ui.Modal, title="Search commands"):
    query = discord.ui.TextInput(label="Command or keyword", placeholder="e.g. ban, filter, music", max_length=50)

    def __init__(self, cog: "Help", prefix: str):
        super().__init__()
        self.cog = cog
        self.prefix = prefix

    async def on_submit(self, interaction: discord.Interaction):
        needle = str(self.query).strip().lower()
        hits = []
        for cmd in self.cog.bot.walk_commands():
            if cmd.hidden or cmd.name == "help":
                continue
            hay = f"{cmd.qualified_name} {' '.join(cmd.aliases)} {short_doc(cmd)}".lower()
            if needle and needle in hay:
                hits.append(cmd)
        hits.sort(key=lambda c: (needle not in c.qualified_name.lower(), c.qualified_name))
        if not hits:
            description = f"No commands matched `{needle}`."
        else:
            lines = [f"`{self.prefix}{c.qualified_name}` — {short_doc(c)}" for c in hits[:20]]
            more = f"\n…and {len(hits) - 20} more." if len(hits) > 20 else ""
            description = "\n".join(lines) + more
        embed = discord.Embed(title=f"Results for “{needle}”", description=description, color=EMBED_COLOR)
        await interaction.response.send_message(embed=embed, ephemeral=True)


class CategorySelect(discord.ui.Select):
    def __init__(self, cog: "Help", counts: dict[str, int]):
        options = [
            discord.SelectOption(
                label=name,
                value=name,
                emoji=emoji,
                description=f"{desc} · {counts.get(name, 0)}"[:100],
            )
            for name, (emoji, desc) in CATEGORIES.items()
            if counts.get(name)
        ]
        super().__init__(placeholder="Click this to open a category", options=options, row=0)
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        view: HelpView = self.view
        view.category = self.values[0]
        view.page = 0
        await view.refresh(interaction)


class HelpView(discord.ui.View):
    def __init__(self, cog: "Help", author_id: int, prefix: str):
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id
        self.prefix = prefix
        self.category: str | None = None
        self.page = 0
        self.message: discord.Message | None = None
        self.catalog = cog.build_catalog()
        counts = {name: sum(count_with_subs(c) for c in cmds) for name, cmds in self.catalog.items()}
        self.counts = counts
        self.add_item(CategorySelect(cog, counts))

        self.home_btn = discord.ui.Button(label="Home", emoji="🏠", style=discord.ButtonStyle.secondary, row=1)
        self.prev_btn = discord.ui.Button(emoji="◀️", style=discord.ButtonStyle.secondary, row=1)
        self.next_btn = discord.ui.Button(emoji="▶️", style=discord.ButtonStyle.secondary, row=1)
        self.home_btn.callback = self._home
        self.prev_btn.callback = self._prev
        self.next_btn.callback = self._next
        self.search_btn = discord.ui.Button(label="Search", emoji="🔍", style=discord.ButtonStyle.secondary, row=2)
        self.search_btn.callback = self._search
        self.add_item(self.search_btn)
        if DASHBOARD_URL:
            self.add_item(discord.ui.Button(label="Dashboard ↗", url=DASHBOARD_URL, row=2))
        if SUPPORT_URL:
            self.add_item(discord.ui.Button(label="Support ↗", url=SUPPORT_URL, row=2))
        self._sync_nav()

    # ---- navigation ----

    def _pages(self) -> int:
        if not self.category:
            return 1
        return max(1, -(-len(self.catalog.get(self.category, [])) // PER_PAGE))

    def _sync_nav(self):
        for btn in (self.home_btn, self.prev_btn, self.next_btn):
            if btn in self.children:
                self.remove_item(btn)
        if self.category:
            self.add_item(self.home_btn)
            if self._pages() > 1:
                self.prev_btn.disabled = self.page <= 0
                self.next_btn.disabled = self.page >= self._pages() - 1
                self.add_item(self.prev_btn)
                self.add_item(self.next_btn)

    async def refresh(self, interaction: discord.Interaction):
        self._sync_nav()
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    async def _home(self, interaction: discord.Interaction):
        self.category = None
        self.page = 0
        await self.refresh(interaction)

    async def _prev(self, interaction: discord.Interaction):
        self.page = max(0, self.page - 1)
        await self.refresh(interaction)

    async def _next(self, interaction: discord.Interaction):
        self.page = min(self._pages() - 1, self.page + 1)
        await self.refresh(interaction)

    async def _search(self, interaction: discord.Interaction):
        await interaction.response.send_modal(SearchModal(self.cog, self.prefix))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run the help command yourself to use this menu.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            if getattr(item, "url", None) is None:
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    # ---- embeds ----

    def current_embed(self) -> discord.Embed:
        if self.category is None:
            return self.cog.overview_embed(self.prefix, self.counts)

        emoji, desc = CATEGORIES[self.category]
        cmds = self.catalog.get(self.category, [])
        start = self.page * PER_PAGE
        lines = []
        for cmd in cmds[start:start + PER_PAGE]:
            line = f"`{self.prefix}{cmd.name}` — {short_doc(cmd)}"
            if isinstance(cmd, commands.Group):
                subs = [c.name for c in cmd.commands if not c.hidden]
                if subs:
                    line += "\n↳ " + ", ".join(f"`{s}`" for s in subs[:12]) + ("…" if len(subs) > 12 else "")
            lines.append(line)
        embed = discord.Embed(
            title=f"{emoji} {self.category}",
            description=f"*{desc}*\n\n" + "\n".join(lines),
            color=EMBED_COLOR,
        )
        embed.set_footer(
            text=f"Page {self.page + 1}/{self._pages()} · {self.counts.get(self.category, 0)} commands · "
                 f"{self.prefix}help <command> for details"
        )
        return embed



def _command_permissions(command: commands.Command) -> str:
    """Human-readable permission requirement for a command card."""
    node = command
    while node is not None:
        perms = _own_permissions(node)
        if perms:
            return perms
        node = node.parent
    return "Everyone"


def _own_permissions(command: commands.Command) -> str:
    perms = command.extras.get("perms")
    if perms:
        return perms
    found: list[str] = []
    for check in command.checks:
        if "is_owner" in getattr(check, "__qualname__", ""):
            found.append("Bot Owner")
        for cell in getattr(check, "__closure__", None) or ():
            try:
                val = cell.cell_contents
            except ValueError:
                continue
            if isinstance(val, dict) and val and all(isinstance(k, str) for k in val):
                found += [k.replace("_", " ").title() for k, v in val.items() if v is True]
            elif isinstance(val, str) and val in discord.Permissions.VALID_FLAGS:
                found.append(val.replace("_", " ").title())
    return ", ".join(dict.fromkeys(found))


def _auto_example(command: commands.Command) -> str:
    """Build a plausible example from the command's required parameters."""
    parts = [command.qualified_name]
    for name, param in command.clean_params.items():
        if param.default is not param.empty or param.kind is param.VAR_POSITIONAL:
            continue
        ann = param.annotation
        text = getattr(ann, "__name__", str(ann)).lower()
        if "member" in text or "user" in text:
            value = "@user"
        elif "role" in text:
            value = "@role"
        elif "channel" in text:
            value = "#channel"
        elif "int" in text or "range" in text:
            value = "5"
        elif name in ("target", "person"):
            value = "@user"
        elif name in ("state", "toggle"):
            value = "on"
        elif name == "duration":
            value = "10m"
        elif name == "reason":
            value = "spamming"
        elif name in ("url", "link"):
            value = "https://example.com"
        else:
            value = name
        parts.append(value)
    return " ".join(parts)


def group_pages(group: commands.Group) -> list[commands.Command]:
    subs = [c for c in group.commands if not c.hidden]
    position = {c.name: i for i, c in enumerate(subs)}  # registration order as the tiebreak
    return sorted(subs, key=lambda c: (c.extras.get("order", 999), position[c.name]))


class GroupJumpSelect(discord.ui.Select):
    def __init__(self, parent: "GroupHelpView"):
        self.group_view = parent
        options = [
            discord.SelectOption(label=c.name[:100], value=str(i), description=short_doc(c)[:100] or None)
            for i, c in enumerate(parent.pages[:25])
        ]
        super().__init__(placeholder="Jump to a command", options=options)

    async def callback(self, interaction: discord.Interaction):
        self.group_view.index = int(self.values[0])
        await interaction.response.edit_message(content=f"Jumped to **{self.group_view.pages[self.group_view.index].name}**.", view=None)
        if self.group_view.message:
            await self.group_view.message.edit(embed=self.group_view.embed(), view=self.parent)


class GroupJumpView(discord.ui.View):
    def __init__(self, parent: "GroupHelpView"):
        super().__init__(timeout=60)
        self.add_item(GroupJumpSelect(parent))


class GroupHelpView(discord.ui.View):
    """One card per subcommand of a group, with a 'Jump to a command' menu."""

    def __init__(self, cog: "Help", group: commands.Group, author_id: int, prefix: str):
        super().__init__(timeout=180)
        self.cog, self.group, self.author_id, self.prefix = cog, group, author_id, prefix
        self.pages = group_pages(group)
        self.index = 0
        self.message: Optional[discord.Message] = None

    def embed(self) -> discord.Embed:
        cmd = self.pages[self.index]
        bot = self.cog.bot
        embed = discord.Embed(
            title=f"Command: {cmd.qualified_name}",
            description=(cmd.description or cmd.short_doc or cmd.help or "No description.").strip()[:1000],
            color=EMBED_COLOR,
        )
        if bot.user:
            embed.set_author(name=bot.user.display_name, icon_url=bot.user.display_avatar.url)
        if cmd.aliases:
            embed.add_field(name="Aliases", value=", ".join(a.title() for a in cmd.aliases), inline=False)
        embed.add_field(name="Permissions", value=_command_permissions(cmd), inline=False)
        sig = f" {cmd.signature}" if cmd.signature else ""
        syntax = f"{cmd.qualified_name}{sig}"
        example = cmd.extras.get("example") or _auto_example(cmd)
        embed.add_field(
            name="How To Use",
            value=f"```\nSyntax:  {syntax}\nExample: {example}\n```",
            inline=False,
        )
        embed.set_footer(text=f"Command {self.index + 1}/{len(self.pages)}")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = (self.index - 1) % len(self.pages)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = (self.index + 1) % len(self.pages)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Jump to a command", style=discord.ButtonStyle.secondary, emoji="📜")
    async def jump(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(view=GroupJumpView(self), ephemeral=True)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


async def send_command_help(ctx: commands.Context, cog: "Help", command: commands.Command):
    """Groups with subcommands get the paged card; everything else gets the plain embed."""
    if isinstance(command, commands.Group) and group_pages(command):
        view = GroupHelpView(cog, command, ctx.author.id, ctx.clean_prefix)
        view.message = await ctx.send(embed=view.embed(), view=view)
        return view.message
    return await ctx.send(embed=cog.command_embed(command, ctx.clean_prefix))


class HelpContext(commands.Context):
    """Context whose send_help() uses our embeds. Needed because the default help
    command is disabled, and many commands call `ctx.send_help(ctx.command)` when
    they're run without arguments."""

    async def send_help(self, entity=None):
        cog = self.bot.get_cog("Help")
        if cog is None:
            return None
        prefix = self.clean_prefix
        if isinstance(entity, str):
            entity = self.bot.get_command(entity)
        if isinstance(entity, commands.Command):
            return await send_command_help(self, cog, entity)
        view = HelpView(cog, self.author.id, prefix)
        view.message = await self.send(embed=view.current_embed(), view=view)
        return view.message


class Help(commands.Cog):
    """Custom help menu."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def build_catalog(self) -> dict[str, list[commands.Command]]:
        catalog: dict[str, list[commands.Command]] = {name: [] for name in CATEGORIES}
        for cmd in sorted(self.bot.commands, key=lambda c: c.name):
            if cmd.hidden or cmd.name == "help":
                continue
            catalog.setdefault(category_of(cmd), []).append(cmd)
        return catalog

    def overview_embed(self, prefix: str, counts: dict[str, int]) -> discord.Embed:
        name = self.bot.user.display_name if self.bot.user else "Help"
        embed = discord.Embed(
            title=name,
            description=(
                "The all-in-one Discord bot for moderation, security, automation, and community management.\n\n"
                f"Browse all available commands using the dropdown below, or use `{prefix}help <command>` "
                "for details on a command."
            ),
            color=EMBED_COLOR,
        )
        if self.bot.user:
            embed.set_thumbnail(url=self.bot.user.display_avatar.url)
        existing = [p for p in POPULAR if self.bot.get_command(p)]
        if existing:
            embed.add_field(
                name="🔥 Popular",
                value=" · ".join(f"`{prefix}{p}`" for p in existing),
                inline=False,
            )
        total = sum(counts.values())
        embed.set_footer(text=f"{total} commands across {sum(1 for v in counts.values() if v)} categories")
        return embed

    def command_embed(self, command: commands.Command, prefix: str) -> discord.Embed:
        embed = discord.Embed(
            title=f"{prefix}{command.qualified_name}",
            description=(command.help or command.description or "No description.").strip()[:1500],
            color=EMBED_COLOR,
        )
        embed.add_field(
            name="Usage",
            value=f"`{prefix}{command.qualified_name} {command.signature}`".replace(" `", "`"),
            inline=False,
        )
        if command.aliases:
            embed.add_field(name="Aliases", value=", ".join(f"`{a}`" for a in command.aliases), inline=False)
        if isinstance(command, commands.Group):
            subs = [c for c in command.commands if not c.hidden]
            if subs:
                text = "\n".join(f"`{c.name}` — {short_doc(c)}" for c in sorted(subs, key=lambda c: c.name))
                embed.add_field(name="Subcommands", value=text[:1024], inline=False)
        top = command.root_parent or command
        embed.set_footer(text=f"Category: {category_of(top)}")
        return embed

    @commands.hybrid_command(name="help", description="Show every command, or details for one command.")
    @app_commands.describe(command="Command to look up, e.g. ban or filter set")
    async def help(self, ctx: commands.Context, *, command: str = None):
        prefix = ctx.clean_prefix
        if command:
            found = self.bot.get_command(command.strip().lstrip(prefix))
            if found is None or found.hidden:
                return await ctx.send(f"No command called `{command}`. Try `{prefix}help` and use the Search button.")
            return await send_command_help(ctx, self, found)

        view = HelpView(self, ctx.author.id, prefix)
        message = await ctx.send(embed=view.current_embed(), view=view)
        view.message = message


async def setup(bot: commands.Bot):
    await bot.add_cog(Help(bot))
