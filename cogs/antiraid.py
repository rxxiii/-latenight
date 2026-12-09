import datetime
import time
from collections import defaultdict, deque
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from database import db


import re

ON_WORDS = ("on", "enable", "enabled", "true", "yes", "1")
AVATAR_ACTIONS = ("kick", "ban")


async def _can_manage(ctx: commands.Context) -> bool:
    if ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id:
        return True
    if await db.guard_is_admin(ctx.guild.id, ctx.author.id, "antiraid"):
        return True
    raise commands.MissingPermissions(["administrator"])


def _row(row, key, default):
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def raid_manager():
    return commands.check(_can_manage)


class AntiRaid(commands.Cog):
    """Detects mass-join raids and can auto-kick accounts that are too new.
    Also supports a manual raid lockdown mode."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # guild_id -> deque of join timestamps, used to detect a burst of joins
        self.recent_joins: dict[int, deque] = defaultdict(deque)
        # (guild_id, user_id) -> deque of (time, channel_id, message_id, content_key, has_link)
        self.sb_history: dict[tuple[int, int], deque] = defaultdict(deque)
        self.sb_handling: set[tuple[int, int]] = set()
        # guild_id -> deque of timestamps when someone tripped the detector
        self.sb_trips: dict[int, deque] = defaultdict(deque)

    @commands.hybrid_group(name="antiraid", invoke_without_command=True, description="Raid protection: join filters, lockdown, mass-join and mass-mention detection.")
    @raid_manager()
    async def antiraid(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    @antiraid.command(name="config", hidden=True)
    @raid_manager()
    async def antiraid_config(self, ctx: commands.Context):
        config = await db.get_antiraid_config(ctx.guild.id)
        embed = discord.Embed(title="Antiraid Configuration", color=discord.Color.blurple())
        embed.add_field(name="Enabled", value="✅" if config["enabled"] else "❌")
        embed.add_field(name="Raid mode", value="🔴 ACTIVE" if config["raid_mode"] else "🟢 inactive")
        embed.add_field(name="Mass-join trigger", value=f"{config['massjoin_count']} joins / {config['massjoin_seconds']}s")
        embed.add_field(name="Min account age", value=f"{config['min_account_age_days']} days → {config['newaccounts_action']}")
        embed.add_field(name="No-avatar filter", value=f"{'✅' if config['avatar'] else '❌'} → {config['avatar_action']}")
        embed.add_field(name="Selfbot/token spam", value=(
            f"{'✅' if _row(config, 'selfbot', 1) else '❌'} {_row(config, 'selfbot_messages', 6)} msgs/"
            f"{_row(config, 'selfbot_seconds', 8)}s, {_row(config, 'selfbot_channels', 3)}+ channels → {_row(config, 'selfbot_action', 'ban')}"))
        embed.add_field(name="Lockdown", value="🔒 active" if config["lockdown"] else "off")
        embed.add_field(name="Logs", value=f"<#{config['log_channel_id']}>" if config["log_channel_id"] else "not set")
        await ctx.send(embed=embed)

    @antiraid.command(name="settings", description="shows current protection toggles, whitelisted users & admins", extras={"order": 15, "example": "antiraid settings", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_settings(self, ctx: commands.Context):
        await ctx.invoke(self.antiraid_config)

    @antiraid.command(name="toggle", description="enable or disable the anti-raid system", extras={"order": 9, "example": "antiraid toggle", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_toggle(self, ctx: commands.Context):
        config = await db.get_antiraid_config(ctx.guild.id)
        new = 0 if config["enabled"] else 1
        await db.set_antiraid_config(ctx.guild.id, enabled=new)
        await ctx.send(f"Antiraid: **{'on' if new else 'off'}**")

    @antiraid.command(name="newaccounts", aliases=["newacc"], description="Block accounts below a minimum age", extras={"order": 3, "example": "antiraid newaccounts 7 kick", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(days="Minimum account age in days (0 disables)", action="kick or ban")
    async def antiraid_newaccounts(self, ctx: commands.Context, days: app_commands.Range[int, 0, 365], action: str = "kick"):
        if action.lower() not in AVATAR_ACTIONS:
            return await ctx.send("Action must be `kick` or `ban`.")
        await db.set_antiraid_config(ctx.guild.id, min_account_age_days=days, newaccounts_action=action.lower())
        await ctx.send(f"Accounts younger than **{days}d** will be **{action.lower()}ed**." if days else "New-account check disabled.")

    @antiraid.command(name="avatar", aliases=["defaultpfp", "pfp"], description="Punish accounts without a profile picture", extras={"order": 1, "example": "antiraid avatar on kick", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(state="on or off", action="kick or ban")
    async def antiraid_avatar(self, ctx: commands.Context, state: str, action: str = "kick"):
        if action.lower() not in AVATAR_ACTIONS:
            return await ctx.send("Action must be `kick` or `ban`.")
        await db.set_antiraid_config(
            ctx.guild.id, avatar=1 if state.lower() in ON_WORDS else 0, avatar_action=action.lower()
        )
        await ctx.send(f"No-avatar filter: **{'on' if state.lower() in ON_WORDS else 'off'}** ({action.lower()})")

    @antiraid.command(name="logging", aliases=["logs", "log"], description="set or remove the antiraid log channel", extras={"order": 10, "example": "antiraid logging #logs", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_logging(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        await db.set_antiraid_config(ctx.guild.id, log_channel_id=channel.id if channel else None)
        await ctx.send(f"Antiraid logs → {channel.mention}." if channel else "Antiraid logging cleared.")

    @antiraid.command(name="reset", description="completely resets the antiraid configuration for this server", extras={"order": 18, "example": "antiraid reset", "perms": "Administrator"})
    @commands.has_permissions(administrator=True)
    async def antiraid_reset(self, ctx: commands.Context):
        await db.reset_antiraid(ctx.guild.id)
        await ctx.send("Antiraid settings reset to defaults.")

    @antiraid.command(name="lockdown", description="enable or disable server lockdown", extras={"order": 12, "example": "antiraid lockdown on", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(state="on or off", role="Role to lock (default: @everyone)")
    async def antiraid_lockdown(self, ctx: commands.Context, state: str, role: Optional[discord.Role] = None):
        target = role or ctx.guild.default_role
        locking = state.lower() in ON_WORDS
        await ctx.defer() if ctx.interaction else None
        changed = 0
        for ch in ctx.guild.text_channels:
            if not ch.permissions_for(ctx.guild.me).manage_channels:
                continue
            try:
                ow = ch.overwrites_for(target)
                if locking:
                    ow.send_messages = False
                elif ow.send_messages is False:
                    ow.send_messages = None
                else:
                    continue
                await ch.set_permissions(target, overwrite=ow if not ow.is_empty() else None,
                                         reason=f"Antiraid lockdown {'on' if locking else 'off'}")
                changed += 1
            except discord.HTTPException:
                pass
        await db.set_antiraid_config(ctx.guild.id, lockdown=1 if locking else 0)
        await ctx.send(f"🔒 Lockdown **{'ON' if locking else 'OFF'}** for {target.mention if role else '@everyone'} ({changed} channels).")

    @antiraid.group(name="admin", invoke_without_command=True, description="allows users to manage antiraid settings", extras={"order": 16, "example": "antiraid admin add @user", "perms": "Server Owner"})
    @raid_manager()
    async def antiraid_admin(self, ctx: commands.Context):
        ids = await db.guard_admin_list(ctx.guild.id, "antiraid")
        await ctx.send("Antiraid admins: " + (", ".join(f"<@{i}>" for i in ids) if ids else "none"))

    @antiraid_admin.command(name="add")
    async def antiraid_admin_add(self, ctx: commands.Context, member: discord.Member):
        if ctx.author.id != ctx.guild.owner_id:
            return await ctx.send("Only the server owner can add antiraid admins.")
        await db.guard_admin_add(ctx.guild.id, member.id, "antiraid")
        await ctx.send(f"{member.mention} can now manage antiraid.")

    @antiraid_admin.command(name="remove")
    async def antiraid_admin_remove(self, ctx: commands.Context, member: discord.Member):
        if ctx.author.id != ctx.guild.owner_id:
            return await ctx.send("Only the server owner can remove antiraid admins.")
        await db.guard_admin_remove(ctx.guild.id, member.id, "antiraid")
        await ctx.send(f"{member.mention} is no longer an antiraid admin.")

    @antiraid.command(name="unadmin", description="prevents an admin from managing antiraid settings", extras={"order": 17, "example": "antiraid unadmin @user", "perms": "Server Owner"})
    async def antiraid_unadmin(self, ctx: commands.Context, member: discord.Member):
        await ctx.invoke(self.antiraid_admin_remove, member=member)

    @antiraid.command(name="state", hidden=True)
    @raid_manager()
    @app_commands.describe(state="on or off")
    async def antiraid_state(self, ctx: commands.Context, state: str):
        await db.set_antiraid_config(ctx.guild.id, enabled=1 if state.lower() in ("on", "enable", "true") else 0)
        await ctx.send(f"Antiraid: **{state}**")

    @antiraid.command(name="massjoin", description="Detect and punish mass join raids", extras={"order": 2, "example": "antiraid massjoin on 10 10", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(state="on or off", count="Joins that trigger raid mode", seconds="Window in seconds")
    async def antiraid_massjoin(self, ctx: commands.Context, state: str, count: Optional[int] = None, seconds: Optional[int] = None):
        if state.isdigit():  # old style: massjoin <count> <seconds>
            state, count, seconds = "on", int(state), count
        fields = {"massjoin": 1 if state.lower() in ON_WORDS else 0}
        if count is not None:
            fields["massjoin_count"] = max(2, min(count, 100))
        if seconds is not None:
            fields["massjoin_seconds"] = max(2, min(seconds, 300))
        await db.set_antiraid_config(ctx.guild.id, **fields)
        c = await db.get_antiraid_config(ctx.guild.id)
        await ctx.send(f"Mass-join detection: **{'on' if fields['massjoin'] else 'off'}** ({c['massjoin_count']} joins / {c['massjoin_seconds']}s)")

    @antiraid.command(name="age", hidden=True)
    @raid_manager()
    @app_commands.describe(days="Minimum account age in days required to join (0 to disable)")
    async def antiraid_age(self, ctx: commands.Context, days: app_commands.Range[int, 0, 365]):
        await db.set_antiraid_config(ctx.guild.id, min_account_age_days=days)
        await ctx.send(f"Minimum account age set to **{days} days**.")

    @antiraid.command(name="raid", description="punish all accounts that joined within a specified duration", extras={"order": 13, "example": "antiraid raid 10m ban", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(duration="e.g. 10m, 1h (or on/off for manual raid mode)", action="kick or ban")
    async def antiraid_raid(self, ctx: commands.Context, duration: str, action: str = "kick"):
        if duration.lower() in ON_WORDS or duration.lower() in ("off", "disable", "false", "no", "0"):
            turning_on = duration.lower() in ON_WORDS
            await db.set_antiraid_config(ctx.guild.id, raid_mode=1 if turning_on else 0)
            return await ctx.send("🚨 Raid mode **ACTIVE**: new joins will be kicked until turned off." if turning_on else "Raid mode lifted.")
        from cogs.moderation import parse_duration
        try:
            delta = parse_duration(duration)
        except ValueError:
            return await ctx.send("Duration must end in s/m/h/d, e.g. `10m`.")
        if action.lower() not in AVATAR_ACTIONS:
            return await ctx.send("Action must be `kick` or `ban`.")
        cutoff = discord.utils.utcnow() - delta
        wl = set(await db.antiraid_whitelist_list(ctx.guild.id))
        targets = [m for m in ctx.guild.members if m.joined_at and m.joined_at >= cutoff and not m.bot
                   and m.id not in wl and m.top_role < ctx.guild.me.top_role and m.id != ctx.guild.owner_id]
        done = 0
        async with ctx.typing():
            for m in targets:
                try:
                    await self._punish_join(m, action.lower(), f"Antiraid raid cleanup by {ctx.author}")
                    done += 1
                except Exception:
                    pass
        await ctx.send(f"🧹 {action.lower().title()}ed **{done}** account(s) that joined in the last {duration}.")

    @antiraid.command(name="recentban", description="ban the most recent members to join the server", extras={"order": 14, "example": "antiraid recentban 5", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(count="How many of the newest members to ban (max 50)")
    async def antiraid_recentban(self, ctx: commands.Context, count: app_commands.Range[int, 1, 50] = 5):
        wl = set(await db.antiraid_whitelist_list(ctx.guild.id))
        newest = sorted((m for m in ctx.guild.members if m.joined_at and not m.bot and m.id not in wl
                         and m.id != ctx.guild.owner_id and m.top_role < ctx.guild.me.top_role),
                        key=lambda m: m.joined_at, reverse=True)[:count]
        done = 0
        for m in newest:
            try:
                await ctx.guild.ban(m, reason=f"Antiraid recentban by {ctx.author}", delete_message_seconds=0)
                done += 1
            except discord.HTTPException:
                pass
        await ctx.send(f"🔨 Banned the **{done}** most recent member(s).")

    @antiraid.command(name="username", description="Filter inappropriate usernames on join", extras={"order": 4, "example": "antiraid username on ban", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(state="on or off", action="kick or ban")
    async def antiraid_username(self, ctx: commands.Context, state: str, action: str = "kick"):
        if action.lower() not in AVATAR_ACTIONS:
            return await ctx.send("Action must be `kick` or `ban`.")
        await db.set_antiraid_config(ctx.guild.id, username=1 if state.lower() in ON_WORDS else 0, username_action=action.lower())
        await ctx.send(f"Username filter: **{'on' if state.lower() in ON_WORDS else 'off'}** ({action.lower()}). Add words with `antiraid words add`.")

    @antiraid.command(name="dehoist", description="Toggle symbol dehoisting for joining members", extras={"order": 5, "example": "antiraid dehoist on", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_dehoist(self, ctx: commands.Context, state: str):
        await db.set_antiraid_config(ctx.guild.id, dehoist=1 if state.lower() in ON_WORDS else 0)
        await ctx.send(f"Dehoist on join: **{'on' if state.lower() in ON_WORDS else 'off'}**")

    @antiraid.group(name="words", invoke_without_command=True, description="Manage filtered words for username raid protection", extras={"order": 6, "example": "antiraid words add badword", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_words(self, ctx: commands.Context):
        words = await db.antiraid_words(ctx.guild.id)
        await ctx.send("Username words: " + (", ".join(f"`{w}`" for w in words)[:1800] or "none"))

    @antiraid_words.command(name="add")
    @raid_manager()
    async def antiraid_words_add(self, ctx: commands.Context, *, words: str):
        lst = [w.strip() for w in words.replace("\n", ",").split(",") if w.strip()]
        for w in lst:
            await db.antiraid_word_add(ctx.guild.id, w)
        await ctx.send(f"Added {len(lst)} username word(s).")

    @antiraid_words.command(name="remove")
    @raid_manager()
    async def antiraid_words_remove(self, ctx: commands.Context, *, words: str):
        n = 0
        for w in [w.strip() for w in words.replace("\n", ",").split(",") if w.strip()]:
            n += await db.antiraid_word_remove(ctx.guild.id, w)
        await ctx.send(f"Removed {n} username word(s).")

    @antiraid.command(name="massmention", description="Detect and punish users sending mass mentions", extras={"order": 7, "example": "antiraid massmention on 10 ban", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(state="on or off", limit="Mentions in one message", action="kick, ban or timeout")
    async def antiraid_massmention(self, ctx: commands.Context, state: str, limit: Optional[int] = None, action: Optional[str] = None):
        fields = {"massmention": 1 if state.lower() in ON_WORDS else 0}
        if limit is not None:
            fields["massmention_limit"] = max(2, min(limit, 100))
        if action:
            if action.lower() not in ("kick", "ban", "timeout"):
                return await ctx.send("Action must be `kick`, `ban` or `timeout`.")
            fields["massmention_action"] = action.lower()
        await db.set_antiraid_config(ctx.guild.id, **fields)
        c = await db.get_antiraid_config(ctx.guild.id)
        await ctx.send(f"Mass-mention protection: **{'on' if fields['massmention'] else 'off'}** ({c['massmention_limit']}+ mentions → {c['massmention_action']})")

    @antiraid.command(name="selfbot", description="Detect selfbot / user-token / rogue-bot spam raids and punish them", extras={"order": 9, "example": "antiraid selfbot on ban 6 8 3", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    @app_commands.describe(
        state="on or off",
        action="kick, ban or timeout",
        messages="Messages within the window that look like a spam burst (default 6)",
        seconds="Window length in seconds (default 8)",
        channels="Different channels hit within the window (default 3)",
    )
    async def antiraid_selfbot(self, ctx: commands.Context, state: str, action: Optional[str] = None,
                               messages: Optional[int] = None, seconds: Optional[int] = None,
                               channels: Optional[int] = None):
        fields = {"selfbot": 1 if state.lower() in ON_WORDS else 0}
        if action:
            if action.lower() not in ("kick", "ban", "timeout"):
                return await ctx.send("Action must be `kick`, `ban` or `timeout`.")
            fields["selfbot_action"] = action.lower()
        if messages is not None:
            fields["selfbot_messages"] = max(3, min(messages, 50))
        if seconds is not None:
            fields["selfbot_seconds"] = max(2, min(seconds, 60))
        if channels is not None:
            fields["selfbot_channels"] = max(2, min(channels, 20))
        await db.set_antiraid_config(ctx.guild.id, **fields)
        c = await db.get_antiraid_config(ctx.guild.id)
        await ctx.send(
            f"Selfbot / token-spam protection: **{'on' if c['selfbot'] else 'off'}** — "
            f"{c['selfbot_messages']}+ messages in {c['selfbot_seconds']}s across {c['selfbot_channels']}+ channels "
            f"(or the same message — or links containing `/` / `discord.gg/` — in {c['selfbot_channels']}+ channels) → **{c['selfbot_action']}** + their recent messages deleted. "
            f"Whitelist trusted bots with `antiraid whitelist add`."
        )

    @antiraid.command(name="unverifiedbot", description="Block unverified or rogue bot joins", extras={"order": 8, "example": "antiraid unverifiedbot on", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_unverifiedbot(self, ctx: commands.Context, state: str):
        await db.set_antiraid_config(ctx.guild.id, unverifiedbot=1 if state.lower() in ON_WORDS else 0)
        await ctx.send(f"Unverified-bot block: **{'on' if state.lower() in ON_WORDS else 'off'}** (whitelist a bot with `antiraid whitelist add` to allow it).")

    @antiraid.command(name="edit", aliases=["setup"], description="configure any antiraid protection module or set up anti-raid", extras={"order": 11, "example": "antiraid edit", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_edit(self, ctx: commands.Context):
        await db.set_antiraid_config(ctx.guild.id, enabled=1, massjoin=1, avatar=1, unverifiedbot=1)
        await ctx.send("🛡️ Antiraid set up: enabled with mass-join detection, no-avatar filter and unverified-bot block. "
                       "Tune with `antiraid <module> ...` (see the command list).")
        await ctx.invoke(self.antiraid_config)

    @antiraid.group(name="whitelist", aliases=["wl"], invoke_without_command=True, description="allows users to bypass the antiraid system", extras={"order": 19, "example": "antiraid whitelist add @user", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_whitelist(self, ctx: commands.Context):
        await ctx.invoke(self.antiraid_whitelist_view)

    @antiraid_whitelist.command(name="add")
    @app_commands.describe(member="Member to exempt from antiraid checks")
    async def antiraid_whitelist_add(self, ctx: commands.Context, member: discord.Member):
        await db.antiraid_whitelist_add(ctx.guild.id, member.id)
        await ctx.send(f"{member.mention} is now whitelisted from antiraid.")

    @antiraid_whitelist.command(name="remove")
    @app_commands.describe(member="Member to remove from the whitelist")
    async def antiraid_whitelist_remove(self, ctx: commands.Context, member: discord.Member):
        await db.antiraid_whitelist_remove(ctx.guild.id, member.id)
        await ctx.send(f"{member.mention} removed from the antiraid whitelist.")

    @antiraid_whitelist.command(name="view")
    async def antiraid_whitelist_view(self, ctx: commands.Context):
        ids = await db.antiraid_whitelist_list(ctx.guild.id)
        if not ids:
            return await ctx.send("No one is whitelisted.")
        await ctx.send("\n".join(f"<@{i}>" for i in ids))


    @antiraid_whitelist.command(name="list")
    @raid_manager()
    async def antiraid_whitelist_list(self, ctx: commands.Context):
        await ctx.invoke(self.antiraid_whitelist_view)

    @antiraid.command(name="unwhitelist", aliases=["uwl"], description="prevents a user from bypassing the antiraid system", extras={"order": 20, "example": "antiraid unwhitelist @user", "perms": "Server Owner, Administrator, Antiraid Admin"})
    @raid_manager()
    async def antiraid_unwhitelist(self, ctx: commands.Context, member: discord.Member):
        await ctx.invoke(self.antiraid_whitelist_remove, member=member)
    @commands.hybrid_command(name="recentban", description="Show the most recent bans in this server.")
    @commands.has_permissions(ban_members=True)
    @app_commands.describe(count="How many recent bans to show (max 25)")
    async def recentban(self, ctx: commands.Context, count: app_commands.Range[int, 1, 25] = 10):
        entries = []
        async for entry in ctx.guild.audit_logs(action=discord.AuditLogAction.ban, limit=count):
            entries.append(f"**{entry.target}** — banned by {entry.user} ({discord.utils.format_dt(entry.created_at, 'R')})")
        if not entries:
            return await ctx.send("No recent bans found.")
        await ctx.send("\n".join(entries)[:2000])

    # ---------- join handling ----------

    async def _punish_join(self, member: discord.Member, action: str, reason: str):
        try:
            if action == "ban":
                await member.guild.ban(member, reason=reason, delete_message_seconds=0)
            else:
                await member.kick(reason=reason)
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        config = await db.get_antiraid_config(guild.id)
        if not config["enabled"]:
            return
        if await db.antiraid_is_whitelisted(guild.id, member.id):
            return

        # Rogue / unverified bots.
        if member.bot and config["unverifiedbot"] and not member.public_flags.verified_bot:
            await self._punish_join(member, "kick", "Antiraid: unverified bot")
            return

        # Inappropriate usernames.
        if config["username"]:
            words = await db.antiraid_words(guild.id)
            names = f"{member.name} {member.display_name} {getattr(member, 'global_name', '') or ''}".lower()
            squashed = re.sub(r"[^a-z0-9]", "", names)
            if any(w in names or re.sub(r"[^a-z0-9]", "", w) in squashed for w in words if w):
                await self._punish_join(member, config["username_action"], "Antiraid: filtered word in username")
                return

        # Dehoist (strip leading symbols so they don't sort above everyone).
        if config["dehoist"] and member.display_name and not member.display_name[0].isalnum():
            clean = member.display_name.lstrip("".join(c for c in member.display_name if not c.isalnum()))
            try:
                await member.edit(nick=(clean or "dehoisted")[:32], reason="Antiraid: dehoist")
            except discord.HTTPException:
                pass

        # Manual raid mode: kick everyone who joins while it's active.
        if config["raid_mode"]:
            try:
                await member.kick(reason="Antiraid: raid mode active")
            except discord.HTTPException:
                pass
            return

        # Minimum account age check.
        if config["min_account_age_days"] > 0:
            age = datetime.datetime.now(datetime.timezone.utc) - member.created_at
            if age.days < config["min_account_age_days"]:
                await self._punish_join(
                    member, config["newaccounts_action"],
                    f"Antiraid: account younger than {config['min_account_age_days']} days",
                )
                return

        # No-avatar filter.
        if config["avatar"] and member.avatar is None:
            await self._punish_join(member, config["avatar_action"], "Antiraid: no profile picture")
            return

        # Mass-join burst detection.
        if not config["massjoin"]:
            return
        now = time.time()
        window = config["massjoin_seconds"]
        joins = self.recent_joins[guild.id]
        joins.append(now)
        while joins and now - joins[0] > window:
            joins.popleft()

        if len(joins) >= config["massjoin_count"]:
            # Trip raid mode automatically.
            await db.set_antiraid_config(guild.id, raid_mode=1)
            if config["log_channel_id"]:
                channel = guild.get_channel(config["log_channel_id"])
                if channel:
                    try:
                        await channel.send(
                            f"🚨 **Raid detected** — {len(joins)} joins in {window}s. Raid mode auto-enabled. "
                            f"Use `,antiraid raid off` once it's safe."
                        )
                    except discord.HTTPException:
                        pass


    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member):
            return
        if not message.mentions and not message.role_mentions and not message.mention_everyone:
            return
        config = await db.get_antiraid_config(message.guild.id)
        if not config["enabled"] or not config["massmention"]:
            return
        count = len({u.id for u in message.mentions}) + len(message.role_mentions)
        if count < config["massmention_limit"]:
            return
        member = message.author
        if member.id == message.guild.owner_id or member.guild_permissions.administrator:
            return
        if await db.antiraid_is_whitelisted(message.guild.id, member.id):
            return
        try:
            await message.delete()
        except discord.HTTPException:
            pass
        action = config["massmention_action"]
        try:
            if action == "ban":
                await message.guild.ban(member, reason="Antiraid: mass mentions", delete_message_seconds=3600)
            elif action == "kick":
                await member.kick(reason="Antiraid: mass mentions")
            else:
                await member.timeout(datetime.timedelta(hours=1), reason="Antiraid: mass mentions")
        except discord.HTTPException:
            pass
        if config["log_channel_id"]:
            ch = message.guild.get_channel(config["log_channel_id"])
            if ch:
                try:
                    await ch.send(f"🚨 {member} sent a message with **{count}** mentions → {action}.",
                                  allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass


    # ---------- selfbot / user-token spam ----------

    @staticmethod
    def _content_key(message: discord.Message) -> str:
        text = re.sub(r"\s+", " ", (message.content or "").lower()).strip()
        if not text:
            text = "|".join(a.filename for a in message.attachments) or "|".join(
                (e.url or e.title or "") for e in message.embeds)
        return text[:200]

    @commands.Cog.listener("on_message")
    async def selfbot_watch(self, message: discord.Message):
        if message.guild is None or not isinstance(message.author, discord.Member):
            return
        if self.bot.user and message.author.id == self.bot.user.id:
            return
        member = message.author
        key = (message.guild.id, member.id)
        if key in self.sb_handling:
            return
        config = await db.get_antiraid_config(message.guild.id)
        if not config["enabled"] or not _row(config, "selfbot", 1):
            return
        if member.id == message.guild.owner_id:
            return
        n_msgs = _row(config, "selfbot_messages", 6)
        window = _row(config, "selfbot_seconds", 8)
        n_chans = _row(config, "selfbot_channels", 3)

        now = time.time()
        hist = self.sb_history[key]
        has_link = "/" in (message.content or "") or "discord.gg" in (message.content or "").lower() \
            or any("/" in (e.url or "") for e in message.embeds)
        hist.append((now, message.channel.id, message.id, self._content_key(message), has_link))
        while hist and now - hist[0][0] > max(window, 20):
            hist.popleft()

        recent = [h for h in hist if now - h[0] <= window]
        chans = {h[1] for h in recent}
        burst = len(recent) >= n_msgs and len(chans) >= n_chans

        same_chans = set()
        if message.content or message.attachments or message.embeds:
            k = hist[-1][3]
            if k:
                same_chans = {h[1] for h in hist if h[3] == k}
        cross_post = len(same_chans) >= n_chans

        # Raiders vary their text, but they all carry a link / invite ("/" or "discord.gg/").
        link_hits = [h for h in hist if h[4] and now - h[0] <= window]
        link_spam = len({h[1] for h in link_hits}) >= n_chans

        if not (burst or cross_post or link_spam):
            return
        if await db.antiraid_is_whitelisted(message.guild.id, member.id):
            return

        self.sb_handling.add(key)
        try:
            await self._handle_selfbot(message, member, config, list(hist),
                                       "same message posted across channels" if cross_post and not burst
                                       else f"links/invites posted in {len({h[1] for h in link_hits})} channels within {window}s"
                                       if link_spam and not burst
                                       else f"{len(recent)} messages in {window}s across {len(chans)} channels")
        finally:
            self.sb_history.pop(key, None)
            self.sb_handling.discard(key)

    async def _handle_selfbot(self, message: discord.Message, member: discord.Member, config, hist, why: str):
        guild = message.guild
        action = _row(config, "selfbot_action", "ban")
        reason = f"Antiraid: selfbot/token spam ({why})"

        # remove everything they just sent
        by_channel: dict[int, list[int]] = defaultdict(list)
        for _, ch_id, msg_id, *_rest in hist:
            by_channel[ch_id].append(msg_id)
        for ch_id, ids in by_channel.items():
            ch = guild.get_channel(ch_id) or guild.get_thread(ch_id)
            if ch is None:
                continue
            try:
                if len(ids) == 1:
                    await ch.get_partial_message(ids[0]).delete()
                else:
                    await ch.delete_messages([discord.Object(id=i) for i in ids[:100]], reason=reason)
            except discord.HTTPException:
                pass

        result = action
        try:
            if action == "ban":
                await guild.ban(member, reason=reason, delete_message_seconds=3600)
            elif action == "kick":
                await member.kick(reason=reason)
            else:
                await member.timeout(datetime.timedelta(hours=1), reason=reason)
        except discord.HTTPException:
            result = f"{action} FAILED (check my role is above theirs + permissions)"

        # several accounts tripping close together = a coordinated raid -> raid mode
        now = time.time()
        trips = self.sb_trips[guild.id]
        trips.append(now)
        while trips and now - trips[0] > 60:
            trips.popleft()
        escalated = False
        if len(trips) >= 3 and not config["raid_mode"]:
            await db.set_antiraid_config(guild.id, raid_mode=1)
            escalated = True

        if config["log_channel_id"]:
            ch = guild.get_channel(config["log_channel_id"])
            if ch:
                try:
                    text = (f"🚨 **Selfbot / token spam** — {member} (`{member.id}`"
                            f"{', bot account' if member.bot else ''}) — {why} → {result}. "
                            f"{len(hist)} message(s) removed.")
                    if escalated:
                        text += "\n🔴 3+ accounts tripped within a minute — **raid mode enabled**. Use `antiraid raid off` when it's safe."
                    await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass


async def setup(bot: commands.Bot):
    await bot.add_cog(AntiRaid(bot))
