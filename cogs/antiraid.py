import datetime
import time
from collections import defaultdict, deque
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from database import db


ON_WORDS = ("on", "enable", "enabled", "true", "yes", "1")
AVATAR_ACTIONS = ("kick", "ban")


async def _can_manage(ctx: commands.Context) -> bool:
    if ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id:
        return True
    if await db.guard_is_admin(ctx.guild.id, ctx.author.id, "antiraid"):
        return True
    raise commands.MissingPermissions(["administrator"])


def raid_manager():
    return commands.check(_can_manage)


class AntiRaid(commands.Cog):
    """Detects mass-join raids and can auto-kick accounts that are too new.
    Also supports a manual raid lockdown mode."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # guild_id -> deque of join timestamps, used to detect a burst of joins
        self.recent_joins: dict[int, deque] = defaultdict(deque)

    @commands.hybrid_group(name="antiraid", invoke_without_command=True)
    @raid_manager()
    async def antiraid(self, ctx: commands.Context):
        await ctx.invoke(self.antiraid_config)

    @antiraid.command(name="config")
    @raid_manager()
    async def antiraid_config(self, ctx: commands.Context):
        config = await db.get_antiraid_config(ctx.guild.id)
        embed = discord.Embed(title="Antiraid Configuration", color=discord.Color.blurple())
        embed.add_field(name="Enabled", value="✅" if config["enabled"] else "❌")
        embed.add_field(name="Raid mode", value="🔴 ACTIVE" if config["raid_mode"] else "🟢 inactive")
        embed.add_field(name="Mass-join trigger", value=f"{config['massjoin_count']} joins / {config['massjoin_seconds']}s")
        embed.add_field(name="Min account age", value=f"{config['min_account_age_days']} days → {config['newaccounts_action']}")
        embed.add_field(name="No-avatar filter", value=f"{'✅' if config['avatar'] else '❌'} → {config['avatar_action']}")
        embed.add_field(name="Lockdown", value="🔒 active" if config["lockdown"] else "off")
        embed.add_field(name="Logs", value=f"<#{config['log_channel_id']}>" if config["log_channel_id"] else "not set")
        await ctx.send(embed=embed)

    @antiraid.command(name="settings", description="Show antiraid settings.")
    @raid_manager()
    async def antiraid_settings(self, ctx: commands.Context):
        await ctx.invoke(self.antiraid_config)

    @antiraid.command(name="toggle", description="Toggle antiraid on or off.")
    @raid_manager()
    async def antiraid_toggle(self, ctx: commands.Context):
        config = await db.get_antiraid_config(ctx.guild.id)
        new = 0 if config["enabled"] else 1
        await db.set_antiraid_config(ctx.guild.id, enabled=new)
        await ctx.send(f"Antiraid: **{'on' if new else 'off'}**")

    @antiraid.command(name="newaccounts", aliases=["newacc"], description="Set min account age and the punishment.")
    @raid_manager()
    @app_commands.describe(days="Minimum account age in days (0 disables)", action="kick or ban")
    async def antiraid_newaccounts(self, ctx: commands.Context, days: app_commands.Range[int, 0, 365], action: str = "kick"):
        if action.lower() not in AVATAR_ACTIONS:
            return await ctx.send("Action must be `kick` or `ban`.")
        await db.set_antiraid_config(ctx.guild.id, min_account_age_days=days, newaccounts_action=action.lower())
        await ctx.send(f"Accounts younger than **{days}d** will be **{action.lower()}ed**." if days else "New-account check disabled.")

    @antiraid.command(name="avatar", description="Punish joining accounts that have no profile picture.")
    @raid_manager()
    @app_commands.describe(state="on or off", action="kick or ban")
    async def antiraid_avatar(self, ctx: commands.Context, state: str, action: str = "kick"):
        if action.lower() not in AVATAR_ACTIONS:
            return await ctx.send("Action must be `kick` or `ban`.")
        await db.set_antiraid_config(
            ctx.guild.id, avatar=1 if state.lower() in ON_WORDS else 0, avatar_action=action.lower()
        )
        await ctx.send(f"No-avatar filter: **{'on' if state.lower() in ON_WORDS else 'off'}** ({action.lower()})")

    @antiraid.command(name="logging", aliases=["logs", "log"], description="Set the antiraid log channel (omit to clear).")
    @raid_manager()
    async def antiraid_logging(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        await db.set_antiraid_config(ctx.guild.id, log_channel_id=channel.id if channel else None)
        await ctx.send(f"Antiraid logs → {channel.mention}." if channel else "Antiraid logging cleared.")

    @antiraid.command(name="reset", description="Reset antiraid settings and whitelist.")
    @commands.has_permissions(administrator=True)
    async def antiraid_reset(self, ctx: commands.Context):
        await db.reset_antiraid(ctx.guild.id)
        await ctx.send("Antiraid settings reset to defaults.")

    @antiraid.command(name="lockdown", description="Lock text channels so nobody can send messages (on/off).")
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

    @antiraid.group(name="admin", invoke_without_command=True, description="Members who can manage antiraid.")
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

    @antiraid.command(name="unadmin", description="Remove an antiraid admin (owner only).")
    async def antiraid_unadmin(self, ctx: commands.Context, member: discord.Member):
        await ctx.invoke(self.antiraid_admin_remove, member=member)

    @antiraid.command(name="state")
    @raid_manager()
    @app_commands.describe(state="on or off")
    async def antiraid_state(self, ctx: commands.Context, state: str):
        await db.set_antiraid_config(ctx.guild.id, enabled=1 if state.lower() in ("on", "enable", "true") else 0)
        await ctx.send(f"Antiraid: **{state}**")

    @antiraid.command(name="massjoin")
    @raid_manager()
    @app_commands.describe(count="Number of joins", seconds="Time window in seconds")
    async def antiraid_massjoin(self, ctx: commands.Context, count: app_commands.Range[int, 2, 100], seconds: app_commands.Range[int, 2, 300]):
        await db.set_antiraid_config(ctx.guild.id, massjoin_count=count, massjoin_seconds=seconds)
        await ctx.send(f"Mass-join trigger set to **{count} joins / {seconds}s**.")

    @antiraid.command(name="age")
    @raid_manager()
    @app_commands.describe(days="Minimum account age in days required to join (0 to disable)")
    async def antiraid_age(self, ctx: commands.Context, days: app_commands.Range[int, 0, 365]):
        await db.set_antiraid_config(ctx.guild.id, min_account_age_days=days)
        await ctx.send(f"Minimum account age set to **{days} days**.")

    @antiraid.command(name="raid")
    @raid_manager()
    @app_commands.describe(state="on to lock the server down manually, off to lift it")
    async def antiraid_raid(self, ctx: commands.Context, state: str):
        turning_on = state.lower() in ("on", "enable", "true")
        await db.set_antiraid_config(ctx.guild.id, raid_mode=1 if turning_on else 0)
        if turning_on:
            await ctx.send("🚨 Raid mode **ACTIVE** — new joins will be kicked until turned off.")
        else:
            await ctx.send("Raid mode lifted.")

    @antiraid.group(name="whitelist", invoke_without_command=True)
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


async def setup(bot: commands.Bot):
    await bot.add_cog(AntiRaid(bot))
