"""
Text + voice leveling.

Members:   ,level [@member]   ,vclevel [@member]   ,leaderboard   ,vcleaderboard
Admins:    ,levels toggle on|off   ,levels config   ,levels edit <option> <value>
           ,levels setxp / addxp / removexp <@user> <amount> [text|voice]
           ,levels setlevel <@user> <level>   ,levels resetxp <@user>
           ,levels role add|remove|list     ,levels sync   ,levels cleanup
           ,levels reset   ,levels test   ,levels variables

XP needed for level L is 100 * L^2 (level 1 = 100 XP, level 10 = 10,000 XP).
"""

import math
import random
import time

import discord
from discord.ext import commands, tasks

from database import db
from cogs import style

COLOR = 0x2B2D31


def level_for(xp: int) -> int:
    return int(math.isqrt(max(0, xp) // 100))


def xp_for(level: int) -> int:
    return 100 * level * level


def progress_bar(fraction: float, width: int = 12) -> str:
    filled = max(0, min(width, round(fraction * width)))
    return "▰" * filled + "▱" * (width - filled)


CONFIG_OPTIONS = {
    "xp_min": ("Minimum XP per message", 1, 500),
    "xp_max": ("Maximum XP per message", 1, 1000),
    "cooldown": ("Seconds between XP-earning messages", 0, 3600),
    "voice_xp": ("XP per minute in voice", 0, 500),
    "voice": ("Voice XP on/off", None, None),
    "channel": ("Level-up announcement channel (or `here`/`off`)", None, None),
    "message": ("Level-up message — see `levels variables`", None, None),
}


class Levels(commands.Cog):
    """XP and levels for chat and voice activity."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._last_xp: dict[tuple[int, int], float] = {}
        self.voice_xp_loop.start()

    def cog_unload(self):
        self.voice_xp_loop.cancel()

    # ---------- granting XP ----------

    @staticmethod
    def _format_message(template: str, member: discord.Member, level: int, xp: int) -> str:
        return (
            template.replace("{user}", member.mention)
            .replace("{user.name}", member.display_name)
            .replace("{level}", str(level))
            .replace("{xp}", str(xp))
            .replace("{server}", member.guild.name)
        )[:1900]

    async def _apply_level_roles(self, member: discord.Member, level: int):
        rows = await db.get_level_roles(member.guild.id)
        me = member.guild.me
        earned = [member.guild.get_role(r["role_id"]) for r in rows if r["level"] <= level]
        earned = [r for r in earned if r and not r.managed and me and r < me.top_role and r not in member.roles]
        if earned:
            try:
                await member.add_roles(*earned, reason=f"Reached level {level}")
            except discord.HTTPException:
                pass

    async def _grant(self, member: discord.Member, kind: str, amount: int, channel=None, config=None):
        config = config or await db.get_level_config(member.guild.id)
        old, new = await db.add_xp(member.guild.id, member.id, kind, amount)
        old_level, new_level = level_for(old), level_for(new)
        if new_level > old_level:
            await self._apply_level_roles(member, new_level)
            target = None
            if config["announce_channel_id"]:
                target = member.guild.get_channel(config["announce_channel_id"])
            target = target or channel
            if target is not None:
                try:
                    await target.send(
                        self._format_message(config["message"] or "{user} reached **level {level}**!", member, new_level, new),
                        allowed_mentions=discord.AllowedMentions(users=[member]),
                    )
                except discord.HTTPException:
                    pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
            return
        config = await db.get_level_config(message.guild.id)
        if not config["enabled"]:
            return
        key = (message.guild.id, message.author.id)
        now = time.time()
        if now - self._last_xp.get(key, 0) < config["cooldown"]:
            return
        self._last_xp[key] = now
        low, high = sorted((config["xp_min"], config["xp_max"]))
        await self._grant(message.author, "text", random.randint(low, high), message.channel, config)

    @tasks.loop(minutes=1)
    async def voice_xp_loop(self):
        for guild in self.bot.guilds:
            config = await db.get_level_config(guild.id)
            if not config["enabled"] or not config["voice_enabled"] or config["voice_xp"] <= 0:
                continue
            for channel in guild.voice_channels:
                humans = [m for m in channel.members if not m.bot]
                if len(humans) < 2:  # no farming alone in a channel
                    continue
                for member in humans:
                    if member.voice and not (member.voice.self_deaf or member.voice.deaf or member.voice.afk):
                        await self._grant(member, "voice", config["voice_xp"], None, config)

    @voice_xp_loop.before_loop
    async def before_voice_xp_loop(self):
        await self.bot.wait_until_ready()

    # ---------- member commands ----------

    async def _rank_card(self, ctx: commands.Context, member: discord.Member, kind: str):
        xp = await db.get_xp(ctx.guild.id, member.id, kind)
        level = level_for(xp)
        floor, ceiling = xp_for(level), xp_for(level + 1)
        fraction = (xp - floor) / (ceiling - floor)
        rank = await db.get_xp_rank(ctx.guild.id, member.id, kind)
        embed = discord.Embed(
            title=f"{member.display_name} — {'Voice' if kind == 'voice' else 'Text'} rank",
            color=COLOR,
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="Level", value=str(level))
        embed.add_field(name="XP", value=f"{xp:,}")
        embed.add_field(name="Rank", value=f"#{rank}" if rank else "—")
        embed.add_field(
            name=f"Progress to level {level + 1}",
            value=f"{progress_bar(fraction)} {xp - floor:,}/{ceiling - floor:,} XP",
            inline=False,
        )
        await ctx.send(embed=embed)

    @commands.command(name="level", aliases=["rank", "lvl"])
    @commands.guild_only()
    async def level(self, ctx: commands.Context, member: discord.Member = None):
        """Show your (or someone's) text level, XP and rank."""
        await self._rank_card(ctx, member or ctx.author, "text")

    @commands.command(name="vclevel", aliases=["vcrank", "vclvl"])
    @commands.guild_only()
    async def vclevel(self, ctx: commands.Context, member: discord.Member = None):
        """Show your (or someone's) voice level, XP and rank."""
        await self._rank_card(ctx, member or ctx.author, "voice")

    async def _leaderboard(self, ctx: commands.Context, kind: str):
        rows = await db.get_xp_leaderboard(ctx.guild.id, kind, 50)
        if not rows:
            return await ctx.send("Nobody has any XP yet.")
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [
            f"{medals.get(i, f'`{i}.`')} <@{r['user_id']}> — level **{level_for(r['xp'])}** · {r['xp']:,} XP"
            for i, r in enumerate(rows[:15], 1)
        ]
        embed = discord.Embed(
            title=f"{'Voice' if kind == 'voice' else 'Text'} leaderboard — {ctx.guild.name}",
            description="\n".join(lines),
            color=COLOR,
        )
        embed.set_footer(text="All-time XP · top 15 shown")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="leaderboard", aliases=["lb", "top"])
    @commands.guild_only()
    async def leaderboard(self, ctx: commands.Context):
        """Top text XP earners."""
        await self._leaderboard(ctx, "text")

    @commands.command(name="vcleaderboard", aliases=["vclb", "vctop"])
    @commands.guild_only()
    async def vcleaderboard(self, ctx: commands.Context):
        """Top voice XP earners."""
        await self._leaderboard(ctx, "voice")

    # ---------- admin commands ----------

    @commands.group(name="levels", invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def levels(self, ctx: commands.Context):
        """Configure the leveling system."""
        await ctx.invoke(self.levels_config)

    @levels.command(name="toggle", aliases=["enable", "disable", "on", "off"])
    async def levels_toggle(self, ctx: commands.Context, state: str = None):
        """Turn leveling on or off."""
        config = await db.get_level_config(ctx.guild.id)
        if state is None:
            value = not config["enabled"]
        elif state.lower() in ("on", "enable", "true", "yes"):
            value = True
        elif state.lower() in ("off", "disable", "false", "no"):
            value = False
        else:
            return await ctx.send("Use `levels toggle on` or `levels toggle off`.")
        await db.set_level_config(ctx.guild.id, enabled=int(value))
        await ctx.send(f"Leveling is now **{'on' if value else 'off'}**.")

    @levels.command(name="config", aliases=["settings"])
    async def levels_config(self, ctx: commands.Context):
        """Show the current leveling settings."""
        c = await db.get_level_config(ctx.guild.id)
        roles = await db.get_level_roles(ctx.guild.id)
        embed = discord.Embed(title="Leveling", color=COLOR)
        embed.add_field(name="Status", value="✅ on" if c["enabled"] else "❌ off")
        embed.add_field(name="XP per message", value=f"{c['xp_min']}–{c['xp_max']} every {c['cooldown']}s")
        embed.add_field(name="Voice XP", value=f"{c['voice_xp']}/min" if c["voice_enabled"] else "off")
        embed.add_field(
            name="Announcements",
            value=f"<#{c['announce_channel_id']}>" if c["announce_channel_id"] else "In the channel where they level up",
        )
        embed.add_field(name="Message", value=c["message"] or "default", inline=False)
        embed.add_field(
            name="Level roles",
            value="\n".join(f"Level {r['level']} → <@&{r['role_id']}>" for r in roles) or "None — `levels role add <level> <@role>`",
            inline=False,
        )
        embed.set_footer(text="Change with: levels edit <option> <value>")
        await ctx.send(embed=embed)

    @levels.command(name="edit", aliases=["set"])
    async def levels_edit(self, ctx: commands.Context, option: str = None, *, value: str = None):
        """Change a leveling option. Run with no arguments to list the options."""
        option = (option or "").lower()
        if option not in CONFIG_OPTIONS or value is None:
            lines = [f"`{k}` — {v[0]}" for k, v in CONFIG_OPTIONS.items()]
            return await ctx.send("Options:\n" + "\n".join(lines))

        if option in ("xp_min", "xp_max", "cooldown", "voice_xp"):
            _, lo, hi = CONFIG_OPTIONS[option]
            if not value.strip().isdigit() or not lo <= int(value) <= hi:
                return await ctx.send(f"`{option}` must be a number from {lo} to {hi}.")
            await db.set_level_config(ctx.guild.id, **{option: int(value)})
        elif option == "voice":
            if value.lower() not in ("on", "off"):
                return await ctx.send("Use `on` or `off`.")
            await db.set_level_config(ctx.guild.id, voice_enabled=int(value.lower() == "on"))
        elif option == "channel":
            if value.lower() in ("off", "none", "here"):
                await db.set_level_config(ctx.guild.id, announce_channel_id=None)
            else:
                try:
                    channel = await commands.TextChannelConverter().convert(ctx, value)
                except commands.BadArgument:
                    return await ctx.send("Give me a channel, or `here`/`off`.")
                await db.set_level_config(ctx.guild.id, announce_channel_id=channel.id)
        else:  # message
            await db.set_level_config(ctx.guild.id, message=value[:500])
        await style.ok(ctx, f"`{option}` updated.")

    async def _xp_edit(self, ctx, member: discord.Member, amount: int, kind: str, mode: str):
        kind = "voice" if kind.lower() in ("voice", "vc") else "text"
        if mode == "set":
            await db.set_xp(ctx.guild.id, member.id, kind, amount)
        else:
            await db.add_xp(ctx.guild.id, member.id, kind, amount if mode == "add" else -amount)
        new = await db.get_xp(ctx.guild.id, member.id, kind)
        await self._apply_level_roles(member, level_for(new))
        await style.ok(ctx, f"{member.display_name} now has **{new:,}** {kind} XP (level {level_for(new)}).")

    @levels.command(name="setxp")
    async def levels_setxp(self, ctx, member: discord.Member, amount: commands.Range[int, 0, 100_000_000], kind: str = "text"):
        """Set a member's XP to an exact value."""
        await self._xp_edit(ctx, member, amount, kind, "set")

    @levels.command(name="addxp")
    async def levels_addxp(self, ctx, member: discord.Member, amount: commands.Range[int, 1, 100_000_000], kind: str = "text"):
        """Add XP to a member."""
        await self._xp_edit(ctx, member, amount, kind, "add")

    @levels.command(name="removexp")
    async def levels_removexp(self, ctx, member: discord.Member, amount: commands.Range[int, 1, 100_000_000], kind: str = "text"):
        """Remove XP from a member."""
        await self._xp_edit(ctx, member, amount, kind, "remove")

    @levels.command(name="setlevel")
    async def levels_setlevel(self, ctx, member: discord.Member, level: commands.Range[int, 0, 1000], kind: str = "text"):
        """Set a member's level directly."""
        await self._xp_edit(ctx, member, xp_for(level), kind, "set")

    @levels.command(name="resetxp")
    async def levels_resetxp(self, ctx, member: discord.Member):
        """Reset a member to level 0 (text and voice)."""
        await db.delete_xp_user(ctx.guild.id, member.id)
        await style.ok(ctx, f"Reset XP for {member.display_name}.")

    @levels.group(name="role", invoke_without_command=True)
    async def levels_role(self, ctx):
        """Roles awarded at certain levels."""
        await ctx.invoke(self.levels_config)

    @levels_role.command(name="add")
    async def levels_role_add(self, ctx, level: commands.Range[int, 1, 1000], role: discord.Role):
        """Give a role when members reach a level."""
        if role.managed or role >= ctx.guild.me.top_role:
            return await style.err(ctx, "I can't hand out that role (managed, or above my highest role).")
        await db.set_level_role(ctx.guild.id, level, role.id)
        await style.ok(ctx, f"Reaching level {level} now gives {role.mention}. Run `levels sync` to apply to existing members.")

    @levels_role.command(name="remove")
    async def levels_role_remove(self, ctx, level: commands.Range[int, 1, 1000]):
        """Remove the role tied to a level."""
        removed = await db.remove_level_role(ctx.guild.id, level)
        await style.ok(ctx, "Removed." if removed else f"No role is set for level {level}.")

    @levels_role.command(name="list")
    async def levels_role_list(self, ctx):
        """List level roles."""
        rows = await db.get_level_roles(ctx.guild.id)
        await ctx.send("\n".join(f"Level {r['level']} → <@&{r['role_id']}>" for r in rows) or "No level roles set.")

    @levels.command(name="sync")
    @commands.bot_has_permissions(manage_roles=True)
    async def levels_sync(self, ctx):
        """Re-apply level roles to everyone based on their current level."""
        count = 0
        async with ctx.typing():
            for user_id in await db.get_xp_user_ids(ctx.guild.id):
                member = ctx.guild.get_member(user_id)
                if member is None:
                    continue
                best = max(
                    level_for(await db.get_xp(ctx.guild.id, user_id, "text")),
                    level_for(await db.get_xp(ctx.guild.id, user_id, "voice")),
                )
                await self._apply_level_roles(member, best)
                count += 1
        await style.ok(ctx, f"Synced level roles for {count} member(s).")

    @levels.command(name="cleanup", aliases=["clean"])
    async def levels_cleanup(self, ctx):
        """Delete XP for members who have left the server."""
        removed = 0
        for user_id in await db.get_xp_user_ids(ctx.guild.id):
            if ctx.guild.get_member(user_id) is None:
                await db.delete_xp_user(ctx.guild.id, user_id)
                removed += 1
        await style.ok(ctx, f"Removed XP for {removed} member(s) who left.")

    @levels.command(name="reset", aliases=["wipe"])
    async def levels_reset(self, ctx):
        """Wipe ALL levels in this server (irreversible). Asks for confirmation."""
        await ctx.send("⚠️ This deletes **everyone's** XP and can't be undone. Type `confirm` within 20 seconds to continue.")
        try:
            reply = await self.bot.wait_for(
                "message", timeout=20,
                check=lambda m: m.author == ctx.author and m.channel == ctx.channel and m.content.lower() == "confirm",
            )
        except Exception:
            return await ctx.send("Cancelled.")
        await db.reset_all_xp(ctx.guild.id)
        await reply.reply("✅ All levels wiped.")

    @levels.command(name="test")
    async def levels_test(self, ctx):
        """Send a sample level-up message."""
        c = await db.get_level_config(ctx.guild.id)
        await ctx.send(self._format_message(c["message"] or "{user} reached **level {level}**!", ctx.author, 5, xp_for(5)))

    @levels.command(name="variables", aliases=["vars"])
    async def levels_variables(self, ctx):
        """Show the variables usable in the level-up message."""
        await ctx.send("`{user}` mention · `{user.name}` display name · `{level}` new level · `{xp}` total XP · `{server}` server name")


async def setup(bot: commands.Bot):
    await bot.add_cog(Levels(bot))
