import datetime
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database import db
from cogs.fakeperms import fake_or_real_permission
from cogs import style

OWNER_USER_ID = int(__import__("os").getenv("OWNER_USER_ID", "0"))


async def _check_bot_can_ban(ctx, member: discord.Member) -> bool:
    me = ctx.guild.me
    if me is None:
        await style.err(ctx, "I couldn't determine my permissions in this server.")
        return False
    if not me.guild_permissions.ban_members:
        await style.err(ctx, "I need the **Ban Members** permission.")
        return False
    if member.id == ctx.guild.owner_id:
        await style.err(ctx, "I can't ban the server owner.")
        return False
    if member.id == me.id:
        await style.err(ctx, "I can't ban myself.")
        return False
    if member.top_role >= me.top_role:
        await ctx.send(
            f"❌ I can't ban {member.mention}. My highest role "
            f"({me.top_role.mention}) must be **above** their highest role "
            f"({member.top_role.mention})."
        )
        return False
    return True


def parse_duration(duration: str) -> datetime.timedelta:
    units = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    unit = duration[-1].lower()
    if unit not in units:
        raise ValueError("not a duration")
    amount = float(duration[:-1])
    return datetime.timedelta(**{units[unit]: amount})


# guild_id -> ids of users/roles protected from moderation (managed by `,immune`; kept
# in memory so this synchronous check doesn't need a database call).
IMMUNE: dict[int, set[int]] = {}


def hierarchy_ok(ctx: commands.Context, target: discord.Member):
    if target.id == ctx.guild.owner_id:
        return False, "You can't take action on the server owner."
    immune_ids = IMMUNE.get(ctx.guild.id)
    if immune_ids and ctx.author.id != ctx.guild.owner_id:
        if target.id in immune_ids or any(r.id in immune_ids for r in getattr(target, "roles", [])):
            return False, "That member is immune from moderation actions."
    if ctx.author.id == ctx.guild.owner_id:
        return True, ""
    if target.top_role >= ctx.author.top_role:
        return False, "You can't take action on someone with an equal or higher role than you."
    return True, ""


def _human_duration(delta: datetime.timedelta) -> str:
    total = int(delta.total_seconds())
    for name, size in (
        ("week", 604800), ("day", 86400), ("hour", 3600),
        ("minute", 60), ("second", 1),
    ):
        if total >= size and total % size == 0:
            value = total // size
            return f"{value} {name}{'' if value == 1 else 's'}"
    return str(delta)


def _no_pings():
    return discord.AllowedMentions.none()


def _parse_hex_color(value):
    if not value:
        return None
    text = str(value).strip().lstrip("#")
    if text.lower() in ("reset", ""):
        return None
    try:
        return discord.Color(int(text, 16))
    except (ValueError, TypeError):
        return None


async def _guild_color(guild_id: int, fallback: discord.Color) -> discord.Color:
    try:
        row = await db.get_guild_config(guild_id)
    except Exception:
        return fallback
    parsed = _parse_hex_color(row["embed_color"]) if row else None
    return parsed or fallback


async def _forward_mod_log(ctx: commands.Context, embed: discord.Embed):
    try:
        row = await db.get_guild_config(ctx.guild.id)
    except Exception:
        return
    channel_id = row["mod_log_channel_id"] if row else None
    if not channel_id or channel_id == ctx.channel.id:
        return
    channel = ctx.guild.get_channel(channel_id)
    if not channel:
        return
    try:
        await channel.send(embed=embed)
    except discord.HTTPException:
        pass


async def _require_reason(ctx: commands.Context, reason: str) -> bool:
    """Returns False (and sends an error) if this server requires a reason
    for this kind of action and the caller left it at the default."""
    if reason != "No reason provided":
        return True
    try:
        row = await db.get_guild_config(ctx.guild.id)
    except Exception:
        return True
    if row and row["reason_enforcement"]:
        await style.err(ctx, "This server requires a reason for that action — add one and try again.")
        return False
    return True


async def _bleed_embed(ctx: commands.Context, text: str, color: discord.Color):
    color = await _guild_color(ctx.guild.id, color)
    embed = discord.Embed(description=text, color=color)
    await ctx.send(embed=embed, allowed_mentions=_no_pings())
    await _forward_mod_log(ctx, embed)


class Moderation(commands.Cog):
    """Ban, kick, timeout, warn, purge, nickname, channel lock, and owner role commands."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.check_nuke_schedule.start()

    def cog_unload(self):
        self.check_nuke_schedule.cancel()

    async def cog_check(self, ctx: commands.Context):
        return ctx.guild is not None

    # ---------- owner-only role command ----------

    @commands.hybrid_command(
        name="giverole",
        description="Give a role to a member (bot owner only).",
    )
    @app_commands.describe(
        member="Member to receive the role",
        role="Role to give",
    )
    async def giverole(self, ctx: commands.Context, member: discord.Member, role: discord.Role):
        # This is deliberately an explicit user-ID check rather than an
        # administrator permission check. Nobody else can use this command.
        if OWNER_USER_ID == 0:
            return await ctx.send(
                "❌ `OWNER_USER_ID` is not configured in Railway Variables."
            )

        if ctx.author.id != OWNER_USER_ID:
            return await style.err(ctx, "You are not authorized to use this command.")

        me = ctx.guild.me
        if me is None:
            return await style.err(ctx, "I couldn't determine my member information.")

        if role.is_default():
            return await style.err(ctx, "I can't assign the `@everyone` role.")

        if role.managed:
            return await style.err(ctx, "I can't assign a managed/integration role.")

        if role >= me.top_role:
            return await ctx.send(
                f"❌ I can't assign {role.mention}. "
                f"My highest role ({me.top_role.mention}) must be above it."
            )

        if member.id == me.id:
            return await style.err(ctx, "I can't assign a role to myself.")

        try:
            await member.add_roles(
                role,
                reason=f"Owner-only role command used by {ctx.author} ({ctx.author.id})",
            )
        except discord.Forbidden:
            return await ctx.send(
                "❌ Discord denied the role change. Make sure my bot role is above "
                "the role I'm trying to assign."
            )
        except discord.HTTPException as e:
            return await style.err(ctx, f"Discord returned an error: `{e}`")

        await ctx.send(
            f"✅ Added {role.mention} to {member.mention}.",
            allowed_mentions=_no_pings(),
        )

    # ---------- ban / kick ----------

    @commands.hybrid_command(name="ban", description="Ban a member from the server.")
    @fake_or_real_permission("ban_members")
    @commands.bot_has_permissions(ban_members=True)
    @app_commands.describe(
        member="Member to ban",
        delete_history="How much recent message history to delete, e.g. 1d, 7d (optional)",
        reason="Reason for the ban",
    )
    async def ban(self, ctx: commands.Context, member: discord.Member, delete_history: str = None, *, reason: str = "No reason provided"):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)
        if not await _require_reason(ctx, reason):
            return

        if delete_history is None:
            try:
                config_row = await db.get_guild_config(ctx.guild.id)
                purge_days = config_row["default_ban_purge_days"] if config_row else 0
            except Exception:
                purge_days = 0
            delete_seconds = max(0, min(int(purge_days or 0) * 86400, 604800))
        else:
            try:
                delete_seconds = int(parse_duration(delete_history).total_seconds())
            except ValueError:
                reason = f"{delete_history} {reason}".strip()
                delete_seconds = 0
            delete_seconds = max(0, min(delete_seconds, 604800))

        await member.ban(reason=f"{ctx.author}: {reason}", delete_message_seconds=delete_seconds)
        await db.log_mod_action(ctx.guild.id, ctx.author.id, "ban", int(time.time()))
        await _bleed_embed(ctx, f"🔨 {ctx.author.mention}: Banned **{member.display_name}** — {reason}", discord.Color.red())

    @commands.hybrid_command(name="unban", description="Unban a user by ID.")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    @app_commands.describe(user_id="The ID of the user to unban")
    async def unban(self, ctx: commands.Context, user_id: str):
        user_id = user_id.strip("<@!>")
        if not user_id.isdigit():
            return await ctx.send("That doesn't look like a valid user ID.")
        if await db.is_hardbanned(ctx.guild.id, int(user_id)):
            return await ctx.send("This user is hardbanned. Use `,hardban remove` first if you're sure you want to unban them.")
        user = discord.Object(id=int(user_id))
        await ctx.guild.unban(user)
        await style.ok(ctx, f"Unbanned user `{user_id}`.")

    @commands.hybrid_command(name="kick", description="Kick a member from the server.")
    @fake_or_real_permission("kick_members")
    @commands.bot_has_permissions(kick_members=True)
    @app_commands.describe(member="Member to kick", reason="Reason for the kick")
    async def kick(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)
        if not await _require_reason(ctx, reason):
            return
        await member.kick(reason=f"{ctx.author}: {reason}")
        await db.log_mod_action(ctx.guild.id, ctx.author.id, "kick", int(time.time()))
        await _bleed_embed(ctx, f"👢 {ctx.author.mention}: Kicked **{member.display_name}** — {reason}", discord.Color.red())

    # ---------- strip ----------

    @commands.command(name="strip", description="Remove all roles with dangerous permissions from a member.")
    @fake_or_real_permission("manage_roles")
    @commands.bot_has_permissions(manage_roles=True)
    async def strip(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)

        from cogs.antinuke import PROTECTED_PERMS
        bad_roles = [
            r for r in member.roles
            if not r.is_default() and not r.managed and r < ctx.guild.me.top_role
            and any(getattr(r.permissions, p, False) for p, _, _ in PROTECTED_PERMS)
        ]
        if not bad_roles:
            return await style.send(ctx, f"{member.mention} doesn't have any roles with dangerous permissions.")

        try:
            await member.remove_roles(*bad_roles, reason=f"{ctx.author}: {reason}")
        except discord.HTTPException as e:
            return await ctx.send(f"❌ Discord returned an error: `{e}`")

        await db.log_mod_action(ctx.guild.id, ctx.author.id, "strip", int(time.time()))
        names = ", ".join(r.mention for r in bad_roles)
        await _bleed_embed(
            ctx, f"🧹 {ctx.author.mention}: Stripped dangerous role(s) from **{member.display_name}** — {names} — {reason}",
            discord.Color.red(),
        )

    # ---------- timeout ----------

    @commands.hybrid_command(name="timeout", aliases=["mute"], description="Timeout a member for a duration (e.g. 10m, 2h, 1d).")
    @fake_or_real_permission("moderate_members")
    @commands.bot_has_permissions(moderate_members=True)
    @app_commands.describe(member="Member to timeout", duration="e.g. 10m, 2h, 1d", reason="Reason for the timeout")
    async def timeout_cmd(self, ctx: commands.Context, member: discord.Member, duration: str = None, *, reason: str = "No reason provided"):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)
        if not await _require_reason(ctx, reason):
            return
        if duration is None:
            try:
                config_row = await db.get_guild_config(ctx.guild.id)
                default_seconds = config_row["default_timeout_seconds"] if config_row else 600
            except Exception:
                default_seconds = 600
            delta = datetime.timedelta(seconds=int(default_seconds or 600))
        else:
            try:
                delta = parse_duration(duration)
            except ValueError:
                return await ctx.send("Duration must end in s/m/h/d/w, e.g. 10m, 2h, 1d")
        if delta > datetime.timedelta(days=28):
            return await ctx.send("Timeouts can be at most 28 days.")
        await member.timeout(delta, reason=f"{ctx.author}: {reason}")
        await db.log_mod_action(ctx.guild.id, ctx.author.id, "timeout", int(time.time()))
        await _bleed_embed(ctx, f"🔇 {ctx.author.mention}: {member.display_name} is now timed out for **{_human_duration(delta)}** — {reason}", discord.Color.red())

    @commands.hybrid_command(name="untimeout", aliases=["unmute"], description="Remove a member's timeout.")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    @app_commands.describe(member="Member to remove timeout from", reason="Reason")
    async def untimeout_cmd(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
        await member.timeout(None, reason=f"{ctx.author}: {reason}")
        await _bleed_embed(ctx, f"🔊 {ctx.author.mention}: {member.display_name} is no longer timed out" + (f" — {reason}" if reason != "No reason provided" else ""), discord.Color.red())

    # ---------- warnings ----------

    @commands.hybrid_command(name="warn", description="Warn a member.")
    @fake_or_real_permission("moderate_members")
    @app_commands.describe(member="Member to warn", reason="Reason for the warning")
    async def warn(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)
        await db.add_warning(ctx.guild.id, member.id, ctx.author.id, reason)
        await db.log_mod_action(ctx.guild.id, ctx.author.id, "warn", int(time.time()))
        await style.send(ctx, f"Warned **{member.display_name}** — {reason}", style.COLOR_WARN)
        try:
            await member.send(f"You were warned in **{ctx.guild.name}**: {reason}")
        except discord.Forbidden:
            pass

    @commands.hybrid_command(name="warnings", aliases=["history"], description="List a member's warnings.")
    @app_commands.describe(member="Member to check")
    async def warnings(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        rows = await db.get_warnings(ctx.guild.id, member.id)
        if not rows:
            return await ctx.send(f"**{member}** has no warnings.")
        embed = discord.Embed(title=f"Warnings for {member}", color=discord.Color.orange())
        for i, row in enumerate(rows[:15], start=1):
            mod = ctx.guild.get_member(row["moderator_id"])
            embed.add_field(name=f"#{i}", value=f"{row['reason']}\n— by {mod.mention if mod else row['moderator_id']}", inline=False)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="clearwarnings", description="Clear all warnings for a member.")
    @commands.has_permissions(moderate_members=True)
    @app_commands.describe(member="Member whose warnings to clear")
    async def clearwarnings(self, ctx: commands.Context, member: discord.Member):
        await db.clear_warnings(ctx.guild.id, member.id)
        await style.ok(ctx, f"Cleared warnings for **{member}**.")

    # ---------- nickname ----------

    @commands.hybrid_command(name="nickname", aliases=["nick"], description="Change (or reset) a member's nickname.")
    @commands.has_permissions(manage_nicknames=True)
    @commands.bot_has_permissions(manage_nicknames=True)
    @app_commands.describe(member="Member to rename", new_nickname="Leave blank to reset to their username")
    async def nickname(self, ctx: commands.Context, member: discord.Member, *, new_nickname: str = None):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)
        await member.edit(nick=new_nickname, reason=f"Changed by {ctx.author}")
        if new_nickname:
            await style.ok(ctx, f"Nickname for {member.mention} set to **{new_nickname}**.")
        else:
            await style.ok(ctx, f"Nickname for {member.mention} reset.")

    @commands.hybrid_command(name="forcenickname", aliases=["fn"], description="Lock a member's nickname — reverts it if they try to change it.")
    @commands.has_permissions(manage_nicknames=True)
    @commands.bot_has_permissions(manage_nicknames=True)
    @app_commands.describe(member="Member to lock", new_nickname="Nickname to lock them to (leave blank if already locked to remove it)")
    async def forcenickname(self, ctx: commands.Context, member: discord.Member, *, new_nickname: str = None):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)
        existing = await db.get_forced_nickname(ctx.guild.id, member.id)
        unlock_words = ("clear", "off", "remove", "unlock", "reset", "none")
        if (new_nickname and new_nickname.strip().lower() in unlock_words) or (not new_nickname and existing):
            if not existing:
                return await ctx.send(f"{member.mention} doesn't have a forced nickname.")
            # remove the lock first, otherwise the listener would revert the reset
            await db.remove_forced_nickname(ctx.guild.id, member.id)
            try:
                await member.edit(nick=None, reason=f"Forced nickname removed by {ctx.author}")
            except discord.HTTPException:
                pass
            return await style.ok(ctx, f"Removed {member.mention}'s forced nickname — it's back to normal.")
        if not new_nickname:
            new_nickname = member.nick or member.name
        new_nickname = new_nickname.strip()
        if len(new_nickname) > 32:
            return await ctx.send("Nicknames can be at most 32 characters.")
        # save the lock first so the change below isn't treated as a bypass attempt
        await db.set_forced_nickname(ctx.guild.id, member.id, new_nickname)
        try:
            await member.edit(nick=new_nickname, reason=f"Force-nicknamed by {ctx.author}")
        except discord.HTTPException:
            await db.remove_forced_nickname(ctx.guild.id, member.id)
            return await ctx.send("I couldn't change their nickname (is their role above mine?).")
        await style.ok(ctx, f"{member.mention}'s nickname is locked to **{new_nickname}**. Run `fn` on them again to remove it.")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.nick == after.nick:
            return
        forced = await db.get_forced_nickname(after.guild.id, after.id)
        if forced and after.nick != forced["nickname"]:
            try:
                await after.edit(nick=forced["nickname"], reason="Nickname is locked")
            except discord.HTTPException:
                pass

    # ---------- purge ----------

    @commands.hybrid_command(name="purge", description="Bulk delete messages in this channel.")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    @app_commands.describe(amount="Number of messages to delete (max 800)")
    async def purge(self, ctx: commands.Context, amount: commands.Range[int, 1, 800]):
        if ctx.interaction:
            await ctx.interaction.response.defer(ephemeral=True)
            deleted = await ctx.channel.purge(limit=amount)
            await ctx.interaction.followup.send(f"🧹 Deleted {len(deleted)} messages.", ephemeral=True)
        else:
            deleted = await ctx.channel.purge(limit=amount + 1)
            msg = await ctx.send(f"🧹 Deleted {len(deleted)} messages.")
            await msg.delete(delay=4)

    @commands.hybrid_command(
        name="clearuser", aliases=["c"],
        description="Delete every message from a member in this channel.",
    )
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True, read_message_history=True)
    @app_commands.describe(member="The member whose messages to delete in this channel")
    async def clearuser(self, ctx: commands.Context, member: discord.Member):
        # Not using purge(limit=...)'s own loop here: purge's limit caps how
        # many messages it SCANS, and its return value is only the ones that
        # matched and got deleted — so "stop once a batch deletes fewer than
        # the limit" doesn't actually mean "reached the start of the
        # channel" (a channel can easily go 1000 messages between two of
        # this member's messages). Walking the full history directly and
        # batching into Discord's real bulk-delete limit (100, under 14 days
        # old) is what actually guarantees "every message", matching what
        # was asked for.
        if ctx.interaction:
            await ctx.interaction.response.defer(ephemeral=True)
        total = 0
        batch: list[discord.Message] = []
        cutoff = discord.utils.utcnow() - datetime.timedelta(days=14)
        reason = f"clearuser by {ctx.author} ({ctx.author.id})"
        async for msg in ctx.channel.history(limit=None):
            if msg.author.id != member.id:
                continue
            if msg.created_at > cutoff:
                batch.append(msg)
                if len(batch) == 100:
                    await ctx.channel.delete_messages(batch, reason=reason)
                    total += len(batch)
                    batch = []
            else:
                await msg.delete(reason=reason)
                total += 1
        if batch:
            await ctx.channel.delete_messages(batch, reason=reason)
            total += len(batch)
        text = f"🧹 Deleted {total} message(s) from {member.mention} in this channel."
        if ctx.interaction:
            await ctx.interaction.followup.send(text, ephemeral=True)
        else:
            msg = await ctx.send(text)
            await msg.delete(delay=5)

    # ---------- lock / unlock / slowmode ----------

    async def _lock_roles(self, guild: discord.Guild):
        staff_role_ids = set(await db.list_staff_roles(guild.id))
        staff_roles = [r for r in guild.roles if not r.managed and r.id in staff_role_ids]
        bot_role = guild.me.top_role if guild.me else None
        locked_roles = [
            r for r in guild.roles
            if not r.managed and r != guild.default_role and r.id not in staff_role_ids and r != bot_role
        ]
        return locked_roles, staff_roles, bot_role

    async def _apply_lock(self, channel: discord.TextChannel):
        # Build the whole new overwrite set and push it in ONE API call
        # (channel.edit(overwrites=...)) instead of one set_permissions()
        # call per role/member — looping calls here routinely hit Discord's
        # per-channel permission rate limit on servers with many staff
        # members, which could make /lock take many minutes (or outlast the
        # interaction's 15-minute follow-up window) to finish.
        locked_roles, staff_roles, bot_role = await self._lock_roles(channel.guild)
        overwrites = dict(channel.overwrites)

        everyone_ow = overwrites.get(channel.guild.default_role) or discord.PermissionOverwrite()
        everyone_ow.send_messages = False
        overwrites[channel.guild.default_role] = everyone_ow

        for role in locked_roles:
            ow = overwrites.get(role) or discord.PermissionOverwrite()
            ow.send_messages = False
            overwrites[role] = ow

        for role in staff_roles:
            ow = overwrites.get(role) or discord.PermissionOverwrite()
            ow.send_messages = True
            overwrites[role] = ow

        if bot_role and bot_role != channel.guild.default_role:
            ow = overwrites.get(bot_role) or discord.PermissionOverwrite()
            ow.send_messages = True
            overwrites[bot_role] = ow

        staff_role_ids = {r.id for r in staff_roles}
        for member in channel.guild.members:
            if member.bot and member.id == self.bot.user.id:
                should_allow = True
            else:
                should_allow = any(r.id in staff_role_ids for r in member.roles)
            if not should_allow:
                continue
            ow = overwrites.get(member) or discord.PermissionOverwrite()
            ow.send_messages = True
            overwrites[member] = ow

        await channel.edit(overwrites=overwrites, reason="Channel locked")

    async def _apply_unlock(self, channel: discord.TextChannel):
        locked_roles, staff_roles, bot_role = await self._lock_roles(channel.guild)
        overwrites = dict(channel.overwrites)

        roles = [channel.guild.default_role, *locked_roles, *staff_roles]
        if bot_role and bot_role != channel.guild.default_role:
            roles.append(bot_role)
        seen = set()
        for role in roles:
            if role.id in seen:
                continue
            seen.add(role.id)
            ow = overwrites.get(role) or discord.PermissionOverwrite()
            ow.send_messages = None
            overwrites[role] = ow

        staff_role_ids = {r.id for r in staff_roles}
        for member in channel.guild.members:
            if member.bot and member.id == self.bot.user.id:
                should_clear = True
            else:
                should_clear = any(r.id in staff_role_ids for r in member.roles)
            if not should_clear:
                continue
            ow = overwrites.get(member) or discord.PermissionOverwrite()
            ow.send_messages = None
            overwrites[member] = ow

        await channel.edit(overwrites=overwrites, reason="Channel unlocked")

    @commands.hybrid_command(name="lock", description="Lock the current channel, or use 'all' to lock every text channel. Staff roles stay able to type.")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @app_commands.describe(target="Use 'all' for every text channel, or leave blank for this channel")
    async def lock(self, ctx: commands.Context, target: str = None):
        if ctx.interaction:
            await ctx.interaction.response.defer()
        if target and target.lower() == "all":
            count = 0
            for channel in ctx.guild.text_channels:
                try:
                    await self._apply_lock(channel)
                    count += 1
                except discord.HTTPException:
                    pass
            return await style.send(ctx, f"Locked {count} text channel(s). Every non-staff role is blocked from typing; bound staff roles remain allowed.", style.COLOR_DANGER)
        channel = ctx.channel
        if target:
            try:
                channel = await commands.TextChannelConverter().convert(ctx, target)
            except commands.BadArgument:
                return await ctx.send(f"Couldn't find a channel matching `{target}`.")
        await self._apply_lock(channel)
        await style.send(ctx, f"Locked {channel.mention}. Every non-staff role is blocked from typing; bound staff roles remain allowed.", style.COLOR_DANGER)

    @commands.hybrid_command(name="unlock", description="Unlock the current channel, or use 'all' to unlock every text channel.")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @app_commands.describe(target="Use 'all' for every text channel, or leave blank for this channel")
    async def unlock(self, ctx: commands.Context, target: str = None):
        if ctx.interaction:
            await ctx.interaction.response.defer()
        if target and target.lower() == "all":
            count = 0
            for channel in ctx.guild.text_channels:
                try:
                    await self._apply_unlock(channel)
                    count += 1
                except discord.HTTPException:
                    pass
            return await style.ok(ctx, f"Unlocked {count} text channel(s).")
        channel = ctx.channel
        if target:
            try:
                channel = await commands.TextChannelConverter().convert(ctx, target)
            except commands.BadArgument:
                return await ctx.send(f"Couldn't find a channel matching `{target}`.")
        await self._apply_unlock(channel)
        await style.ok(ctx, f"Unlocked {channel.mention}.")

    @commands.hybrid_command(name="slowmode", description="Set slowmode delay for this channel (seconds).")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    @app_commands.describe(seconds="Delay in seconds (0 to disable, max 21600)")
    async def slowmode(self, ctx: commands.Context, seconds: commands.Range[int, 0, 21600]):
        await ctx.channel.edit(slowmode_delay=seconds)
        await style.ok(ctx, "Slowmode disabled." if seconds == 0 else f"Slowmode set to {seconds}s.")

    # ---------- nuke / scheduled nuke ----------

    async def _execute_nuke(self, channel: discord.TextChannel, reason: str, message: str | None = None):
        position = channel.position
        new_channel = await channel.clone(reason=reason)
        await new_channel.edit(position=position)
        await channel.delete(reason=reason)
        if message:
            await new_channel.send(message)
        else:
            embed = discord.Embed(title="💥 Channel Nuked", description="This channel has been cleared.", color=discord.Color.red())
            await new_channel.send(embed=embed)
        return new_channel

    @commands.hybrid_group(name="nuke", invoke_without_command=True, description="Nuke this channel, or manage scheduled nukes with add/view/remove.")
    @commands.has_permissions(administrator=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def nuke(self, ctx: commands.Context):
        if ctx.interaction:
            return await ctx.send_help(ctx.command)
        try:
            await self._execute_nuke(ctx.channel, f"Nuked by {ctx.author}")
        except discord.HTTPException as e:
            await ctx.send(f"Couldn't nuke this channel: {e}")

    @nuke.command(name="add", description="Schedule a channel to be nuked repeatedly.")
    @commands.has_permissions(administrator=True)
    @commands.bot_has_permissions(manage_channels=True)
    @app_commands.describe(channel="Channel to schedule nuking", interval="How often, e.g. 12h, 1d", message="Message posted after each scheduled nuke")
    async def nuke_add(self, ctx: commands.Context, channel: discord.TextChannel, interval: str, *, message: str = "This channel has been cleared."):
        try:
            delta = parse_duration(interval)
        except ValueError:
            return await ctx.send("Interval must end in s/m/h/d/w, e.g. 12h, 1d.")
        if delta.total_seconds() < 60:
            return await ctx.send("Scheduled nukes must be at least 1 minute apart.")
        interval_minutes = max(1, int(delta.total_seconds() // 60))
        next_run = int(time.time() + delta.total_seconds())
        await db.add_nuke_schedule(ctx.guild.id, channel.id, interval_minutes, message, next_run)
        await style.send(ctx, f"{channel.mention} will nuke every `{interval}`. Next nuke: {discord.utils.format_dt(discord.utils.utcnow().fromtimestamp(next_run), 'R')}", style.COLOR_DANGER)

    @nuke.command(name="view", description="View the scheduled nuke for a channel.")
    @commands.has_permissions(administrator=True)
    @app_commands.describe(channel="Channel to check")
    async def nuke_view(self, ctx: commands.Context, channel: discord.TextChannel):
        row = await db.get_nuke_schedule(channel.id)
        if row is None:
            return await ctx.send(f"No scheduled nuke for {channel.mention}.")
        embed = discord.Embed(title=f"Scheduled Nuke — #{channel.name}", color=discord.Color.red())
        embed.add_field(name="Interval", value=f"Every {row['interval_minutes']} minutes", inline=False)
        embed.add_field(name="Message after nuke", value=row["message"], inline=False)
        embed.add_field(name="Next run", value=discord.utils.format_dt(discord.utils.utcnow().fromtimestamp(row["next_run"]), "R"), inline=False)
        await ctx.send(embed=embed)

    @nuke.command(name="remove", description="Cancel the scheduled nuke for a channel.")
    @commands.has_permissions(administrator=True)
    @app_commands.describe(channel="Channel to stop nuking")
    async def nuke_remove(self, ctx: commands.Context, channel: discord.TextChannel):
        await db.remove_nuke_schedule(channel.id)
        await ctx.send(f"Cancelled the scheduled nuke for {channel.mention}.")

    @tasks.loop(minutes=1)
    async def check_nuke_schedule(self):
        due = await db.get_due_nuke_schedules(int(time.time()))
        for entry in due:
            guild = self.bot.get_guild(entry["guild_id"])
            channel = guild.get_channel(entry["channel_id"]) if guild else None
            if channel is None:
                await db.remove_nuke_schedule(entry["channel_id"])
                continue
            try:
                new_channel = await self._execute_nuke(channel, "Scheduled nuke", entry["message"])
                await db.remove_nuke_schedule(entry["channel_id"])
                next_run = int(time.time()) + entry["interval_minutes"] * 60
                await db.add_nuke_schedule(entry["guild_id"], new_channel.id, entry["interval_minutes"], entry["message"], next_run)
            except discord.HTTPException:
                continue

    @check_nuke_schedule.before_loop
    async def before_check_nuke_schedule(self):
        await self.bot.wait_until_ready()

    # ---------- fix server ----------

    @commands.hybrid_group(name="fix", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def fix(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    @fix.command(name="server", description="Disable threads, activities, application commands, and external apps across every channel.")
    @commands.has_permissions(administrator=True)
    @commands.bot_has_permissions(manage_channels=True, manage_roles=True)
    async def fix_server(self, ctx: commands.Context):
        count = 0
        for channel in ctx.guild.channels:
            if not isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.ForumChannel, discord.CategoryChannel)):
                continue
            overwrite = channel.overwrites_for(ctx.guild.default_role)
            overwrite.create_public_threads = False
            overwrite.create_private_threads = False
            overwrite.send_messages_in_threads = False
            overwrite.use_application_commands = False
            overwrite.use_embedded_activities = False
            overwrite.use_external_apps = False
            try:
                await channel.set_permissions(ctx.guild.default_role, overwrite=overwrite)
                count += 1
            except discord.HTTPException:
                pass
        await style.ok(ctx, f"Server fixed — threads, activities, application commands, and external apps disabled across {count} channel(s).")


async def setup(bot: commands.Bot):
    await bot.add_cog(Moderation(bot))
