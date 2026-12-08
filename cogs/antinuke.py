import json
import time
from collections import defaultdict, deque
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from database import db

ON_WORDS = ("on", "enable", "enabled", "true", "yes", "1")
PUNISHMENTS = ("ban", "kick", "strip")
MODULES = ("ban", "kick", "role", "channel", "botadd", "vanity")
MODULE_LABELS = {
    "ban": "Mass ban",
    "kick": "Mass kick",
    "role": "Role create/delete/edit",
    "channel": "Channel create/delete/edit",
    "botadd": "Unauthorized bot add",
    "vanity": "Vanity URL change",
}
DANGEROUS_PERMS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels",
    "ban_members", "kick_members", "manage_webhooks", "mention_everyone",
)
DEFAULT_OPTS = {"threshold": 1, "time": 60, "do": "ban"}


def is_on(value: str) -> bool:
    return str(value).lower() in ON_WORDS


async def _can_manage(ctx: commands.Context) -> bool:
    """Server admins and members added with `antinuke admin add` can run antinuke commands."""
    if ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id:
        return True
    if await db.guard_is_admin(ctx.guild.id, ctx.author.id, "antinuke"):
        return True
    raise commands.MissingPermissions(["administrator"])


def antinuke_manager():
    return commands.check(_can_manage)


def get_opts(config, module: str) -> dict:
    try:
        stored = json.loads(config["opts"] or "{}")
    except (ValueError, TypeError, KeyError, IndexError):
        stored = {}
    out = dict(DEFAULT_OPTS)
    out.update(stored.get(module, {}))
    return out


class AntiNuke(commands.Cog):
    """Watches the audit log for destructive actions and punishes whoever did
    it, unless they're whitelisted or the server owner. Each module has its own
    threshold, time window and punishment."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (guild_id, user_id, module) -> deque of timestamps
        self.counters: dict[tuple, deque] = defaultdict(deque)

    # ---------- helpers ----------

    async def is_protected(self, guild: discord.Guild, user: discord.abc.User) -> bool:
        """True if this user should be PUNISHED for a dangerous action, i.e.
        they are NOT the owner, NOT the bot itself, and NOT whitelisted."""
        if user.id == guild.owner_id or user.id == self.bot.user.id:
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

    async def punish(self, guild: discord.Guild, user: discord.abc.User, reason: str, mode: str = "ban"):
        config = await db.get_antinuke_config(guild.id)
        done = []
        member = guild.get_member(user.id)
        if member is None:
            try:
                member = await guild.fetch_member(user.id)
            except discord.HTTPException:
                member = None
        if mode in ("ban", "strip") and member:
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

        embed = discord.Embed(
            title="🛡️ Antinuke Triggered",
            description=(
                f"**User:** {user} (`{user.id}`)\n**Action:** {reason}\n"
                f"**Response:** {', '.join(done) or 'nothing (missing permissions?)'}"
            ),
            color=discord.Color.red(),
        )
        await self._log(guild, config, embed)

    async def _trip(self, guild, config, user, module: str, reason: str):
        """Count one dangerous action; punish when the module's threshold is hit."""
        opts = get_opts(config, module)
        count = self._hit(guild.id, user.id, module, max(1, int(opts["time"])))
        if count >= int(opts["threshold"]):
            self.counters[(guild.id, user.id, module)].clear()
            await self.punish(guild, user, reason, opts["do"])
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

    # ---------- commands ----------

    @commands.hybrid_group(name="antinuke", aliases=["an"], invoke_without_command=True)
    @antinuke_manager()
    async def antinuke(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    async def _send_settings(self, ctx: commands.Context):
        config = await db.get_antinuke_config(ctx.guild.id)
        embed = discord.Embed(title="Antinuke Configuration", color=discord.Color.blurple())
        embed.add_field(name="Enabled", value="✅" if config["enabled"] else "❌")
        embed.add_field(name="Permission guard", value="✅" if config["permguard"] else "❌")
        logch = f"<#{config['log_channel_id']}>" if config["log_channel_id"] else "not set"
        embed.add_field(name="Logs", value=logch)
        for m in MODULES:
            o = get_opts(config, m)
            embed.add_field(
                name=MODULE_LABELS[m],
                value=f"{'✅' if config[m] else '❌'} {o['threshold']} per {o['time']}s → {o['do']}",
                inline=False,
            )
        await ctx.send(embed=embed)

    @antinuke.command(
        name="edit", aliases=["setup"],
        description="configure any protection module or set up anti-nuke",
        extras={"order": 1, "example": "antinuke edit ban on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"},
    )
    @antinuke_manager()
    @app_commands.describe(module="ban, kick, role, channel, botadd, vanity or all (omit for quick setup)",
                           state="on or off", threshold="Actions allowed in the window",
                           seconds="Time window", punishment="ban, kick or strip")
    async def antinuke_edit(self, ctx, module: Optional[str] = None, state: str = "on",
                            threshold: Optional[int] = None, seconds: Optional[int] = None,
                            punishment: Optional[str] = None):
        """Quick setup when run alone; otherwise edit one module (or `all`)."""
        if module is None:
            await db.set_antinuke_config(ctx.guild.id, enabled=1, **{m: 1 for m in MODULES})
            await ctx.send("🛡️ Antinuke set up: enabled with every module on. Tune one with "
                           "`antinuke edit <module> on <threshold> <seconds> <ban|kick|strip>`.")
            return await self._send_settings(ctx)
        module = module.lower()
        if module == "all":
            for m in MODULES:
                await self._set_module(ctx, m, state, threshold, seconds, punishment)
            return
        if module not in MODULES:
            return await ctx.send(f"Module must be one of: {', '.join(MODULES)}, all.")
        await self._set_module(ctx, module, state, threshold, seconds, punishment)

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

    async def _set_module(self, ctx, module: str, state: str,
                          threshold: Optional[int], seconds: Optional[int], punishment: Optional[str]):
        config = await db.get_antinuke_config(ctx.guild.id)
        fields = {module: 1 if is_on(state) else 0}
        opts = {}
        try:
            opts = json.loads(config["opts"] or "{}")
        except ValueError:
            pass
        cur = dict(opts.get(module, {}))
        if threshold is not None:
            cur["threshold"] = max(1, min(threshold, 100))
        if seconds is not None:
            cur["time"] = max(1, min(seconds, 3600))
        if punishment is not None:
            if punishment.lower() not in PUNISHMENTS:
                return await ctx.send(f"Punishment must be one of: {', '.join(PUNISHMENTS)}.")
            cur["do"] = punishment.lower()
        if cur:
            opts[module] = cur
            fields["opts"] = json.dumps(opts)
        await db.set_antinuke_config(ctx.guild.id, **fields)
        o = get_opts(await db.get_antinuke_config(ctx.guild.id), module)
        await ctx.send(
            f"{MODULE_LABELS[module]}: **{'on' if is_on(state) else 'off'}** "
            f"({o['threshold']} per {o['time']}s → {o['do']})"
        )

    @antinuke.command(name="ban", hidden=True, description="configure the ban protection module", extras={"order": 92, "example": "antinuke ban on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off", threshold="Bans allowed before punishing", seconds="Time window", punishment="ban, kick or strip")
    async def antinuke_ban(self, ctx, state: str, threshold: Optional[int] = None, seconds: Optional[int] = None, punishment: Optional[str] = None):
        await self._set_module(ctx, "ban", state, threshold, seconds, punishment)

    @antinuke.command(name="kick", hidden=True, description="configure the kick protection module", extras={"order": 92, "example": "antinuke kick on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off", threshold="Kicks allowed before punishing", seconds="Time window", punishment="ban, kick or strip")
    async def antinuke_kick(self, ctx, state: str, threshold: Optional[int] = None, seconds: Optional[int] = None, punishment: Optional[str] = None):
        await self._set_module(ctx, "kick", state, threshold, seconds, punishment)

    @antinuke.command(name="role", hidden=True, description="configure the role protection module", extras={"order": 92, "example": "antinuke role on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off", threshold="Role changes allowed", seconds="Time window", punishment="ban, kick or strip")
    async def antinuke_role(self, ctx, state: str, threshold: Optional[int] = None, seconds: Optional[int] = None, punishment: Optional[str] = None):
        await self._set_module(ctx, "role", state, threshold, seconds, punishment)

    @antinuke.command(name="channel", hidden=True, description="configure the channel protection module", extras={"order": 92, "example": "antinuke channel on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off", threshold="Channel changes allowed", seconds="Time window", punishment="ban, kick or strip")
    async def antinuke_channel(self, ctx, state: str, threshold: Optional[int] = None, seconds: Optional[int] = None, punishment: Optional[str] = None):
        await self._set_module(ctx, "channel", state, threshold, seconds, punishment)

    @antinuke.command(name="botadd", hidden=True, description="configure the botadd protection module", extras={"order": 92, "example": "antinuke botadd on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off", punishment="ban, kick or strip")
    async def antinuke_botadd(self, ctx, state: str, punishment: Optional[str] = None):
        await self._set_module(ctx, "botadd", state, None, None, punishment)

    @antinuke.command(name="vanity", hidden=True, description="configure the vanity protection module", extras={"order": 92, "example": "antinuke vanity on 3 60 ban", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off", punishment="ban, kick or strip")
    async def antinuke_vanity(self, ctx, state: str, punishment: Optional[str] = None):
        await self._set_module(ctx, "vanity", state, None, None, punishment)

    @antinuke.command(name="permissions", aliases=['permguard', 'guard'], description="Guard dangerous Discord permissions when members grant or remove them", extras={"order": 2, "example": "antinuke permissions on", "perms": "Server Owner, Administrator, Antinuke Admin"})
    @antinuke_manager()
    @app_commands.describe(state="on or off")
    async def antinuke_permissions(self, ctx, state: str):
        await db.set_antinuke_config(ctx.guild.id, permguard=1 if is_on(state) else 0)
        await ctx.send(
            f"Permission guard: **{'on' if is_on(state) else 'off'}** — giving roles with "
            f"{', '.join(DANGEROUS_PERMS[:4])}… to others is blocked for non-whitelisted users."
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
        if not await self.is_protected(guild, entry.user):
            return

        A = discord.AuditLogAction
        action = entry.action

        if config["ban"] and action == A.ban:
            await self._trip(guild, config, entry.user, "ban", "Mass/unauthorized ban")

        elif config["kick"] and action == A.kick:
            await self._trip(guild, config, entry.user, "kick", "Mass/unauthorized kick")

        elif config["role"] and action in (A.role_create, A.role_delete, A.role_update):
            await self._trip(guild, config, entry.user, "role", "Unauthorized role change")

        elif config["channel"] and action in (A.channel_create, A.channel_delete, A.channel_update):
            await self._trip(guild, config, entry.user, "channel", "Unauthorized channel change")

        elif config["botadd"] and action == A.bot_add:
            punished = await self._trip(guild, config, entry.user, "botadd", "Unauthorized bot add")
            target = entry.target
            if punished and isinstance(target, (discord.Member, discord.User)):
                try:
                    await guild.kick(target, reason="Antinuke: unauthorized bot")
                except discord.HTTPException:
                    pass

        elif config["vanity"] and action == A.guild_update:
            before = getattr(entry.before, "vanity_url_code", None)
            after = getattr(entry.after, "vanity_url_code", None)
            if before != after:
                await self._trip(guild, config, entry.user, "vanity", "Unauthorized vanity URL change")

        elif config["permguard"] and action == A.member_role_update:
            await self._guard_permissions(guild, config, entry)

    async def _guard_permissions(self, guild, config, entry):
        """Someone gave a member a role with dangerous permissions."""
        added = getattr(entry.after, "roles", None) or []
        bad = []
        for r in added:
            role = guild.get_role(r.id)
            if role and any(getattr(role.permissions, p) for p in DANGEROUS_PERMS):
                bad.append(role)
        if not bad:
            return
        target = entry.target
        member = guild.get_member(getattr(target, "id", 0))
        if member:
            try:
                await member.remove_roles(*bad, reason="Antinuke: dangerous permissions granted")
            except discord.HTTPException:
                pass
        opts = get_opts(config, "role")
        await self.punish(guild, entry.user, "Granted a role with dangerous permissions", opts["do"])


async def setup(bot: commands.Bot):
    await bot.add_cog(AntiNuke(bot))
