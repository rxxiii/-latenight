"""
Autoroles: roles given automatically to new members (and/or bots).

    ,autorole add <@role> [duration]    give new members this role (optionally temporary, e.g. 7d)
    ,autorole bot <@role>               toggle a role given to new BOTS
    ,autorole remove <@role>
    ,autorole list
    ,autorole reset
"""

import time

import discord
from discord.ext import commands, tasks

from database import db
from cogs.moderation_extended import parse_duration
from cogs import style


def _fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "permanent"
    for name, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}{name}"
    return f"{seconds}s"


class Autorole(commands.Cog):
    """Roles handed out automatically when someone joins."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.remove_expired.start()

    def cog_unload(self):
        self.remove_expired.cancel()

    # ---------- giving roles ----------

    async def _give(self, member: discord.Member):
        rows = await db.get_autoroles(member.guild.id)
        me = member.guild.me
        for row in rows:
            if (row["kind"] == "bot") != member.bot:
                continue
            role = member.guild.get_role(row["role_id"])
            if role is None or role.managed or me is None or role >= me.top_role:
                continue
            try:
                await member.add_roles(role, reason="Autorole")
            except discord.HTTPException:
                continue
            if row["duration"]:
                await db.add_temp_role(member.guild.id, member.id, role.id, int(time.time()) + row["duration"])

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if not member.pending:  # members still in rules screening get it once they pass
            await self._give(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.pending and not after.pending:
            await self._give(after)

    @tasks.loop(minutes=1)
    async def remove_expired(self):
        for row in await db.get_due_temp_roles(int(time.time())):
            guild = self.bot.get_guild(row["guild_id"])
            member = guild.get_member(row["user_id"]) if guild else None
            role = guild.get_role(row["role_id"]) if guild else None
            if member and role:
                try:
                    await member.remove_roles(role, reason="Temporary autorole expired")
                except discord.HTTPException:
                    pass
            await db.delete_temp_role(row["id"])

    @remove_expired.before_loop
    async def before_remove_expired(self):
        await self.bot.wait_until_ready()

    # ---------- commands ----------

    @commands.group(name="autorole", invoke_without_command=True)
    @commands.has_permissions(manage_guild=True, manage_roles=True)
    @commands.guild_only()
    async def autorole(self, ctx: commands.Context):
        """Roles given automatically to new members."""
        await ctx.invoke(self.autorole_list)

    def _check_role(self, ctx: commands.Context, role: discord.Role) -> str | None:
        if role.managed or role.is_default():
            return "That role can't be assigned manually."
        if role >= ctx.guild.me.top_role:
            return "That role is above my highest role, so I can't give it out."
        if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
            return "You can't set an autorole that's above your own highest role."
        return None

    @autorole.command(name="add", aliases=["set"])
    async def autorole_add(self, ctx: commands.Context, role: discord.Role, duration: str = None):
        """Give new members this role. Add a duration (e.g. 7d) to make it temporary."""
        error = self._check_role(ctx, role)
        if error:
            return await style.err(ctx, f"{error}")
        seconds = None
        if duration:
            try:
                seconds = int(parse_duration(duration).total_seconds())
            except ValueError as exc:
                return await ctx.send(str(exc))
        await db.add_autorole(ctx.guild.id, role.id, "human", seconds)
        await style.ok(ctx, f"New members will get {role.mention} ({_fmt_duration(seconds)}).")

    @autorole.command(name="bot")
    async def autorole_bot(self, ctx: commands.Context, role: discord.Role):
        """Toggle a role given to new bots."""
        existing = {(r["role_id"], r["kind"]) for r in await db.get_autoroles(ctx.guild.id)}
        if (role.id, "bot") in existing:
            await db.remove_autorole(ctx.guild.id, role.id)
            return await ctx.send(f"Removed {role.mention} from the bot autoroles.")
        error = self._check_role(ctx, role)
        if error:
            return await style.err(ctx, f"{error}")
        await db.add_autorole(ctx.guild.id, role.id, "bot", None)
        await style.ok(ctx, f"New bots will get {role.mention}.")

    @autorole.command(name="remove", aliases=["delete"])
    async def autorole_remove(self, ctx: commands.Context, role: discord.Role):
        """Stop giving this role to new members."""
        removed = await db.remove_autorole(ctx.guild.id, role.id)
        await ctx.send(f"Removed {role.mention}." if removed else f"{role.mention} wasn't an autorole.")

    @autorole.command(name="list")
    async def autorole_list(self, ctx: commands.Context):
        """Show every configured autorole."""
        rows = await db.get_autoroles(ctx.guild.id)
        if not rows:
            return await ctx.send("No autoroles set. Use `autorole add <@role>`.")
        lines = [
            f"<@&{r['role_id']}> — {'bots' if r['kind'] == 'bot' else 'members'}, {_fmt_duration(r['duration'])}"
            for r in rows
        ]
        await ctx.send(embed=discord.Embed(title="Autoroles", description="\n".join(lines), color=0x2B2D31))

    @autorole.command(name="reset", aliases=["clear"])
    async def autorole_reset(self, ctx: commands.Context):
        """Remove every autorole."""
        await db.clear_autoroles(ctx.guild.id)
        await style.ok(ctx, "All autoroles cleared.")


async def setup(bot: commands.Bot):
    await bot.add_cog(Autorole(bot))
