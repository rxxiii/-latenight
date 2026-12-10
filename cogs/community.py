"""Community features that round out the bot's command set: an invite
tracker, reminders, reaction polls, a suggestion box, and birthdays.

Everything here is prefix-only (not hybrid/slash) on purpose: the bot is
already close to Discord's 100 top-level slash command limit, and none of
these need a slash form to be useful.
"""
import datetime
import json
import logging
import re
import time
from typing import Optional

import discord
from discord.ext import commands, tasks

from database import db
from cogs import style

_log = logging.getLogger("bleedclone")

DURATION_RE = re.compile(r"(\d+)\s*(d|h|m|s|w)", re.IGNORECASE)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
NUMBER_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]


def parse_duration(text: str) -> Optional[int]:
    """'1d2h30m' / '45m' / '2 hours' -> seconds, or None if nothing parsed."""
    text = text.lower().replace("hours", "h").replace("hour", "h").replace("minutes", "m") \
        .replace("minute", "m").replace("mins", "m").replace("seconds", "s").replace("days", "d") \
        .replace("day", "d").replace("weeks", "w").replace("week", "w")
    total = 0
    for amount, unit in DURATION_RE.findall(text):
        total += int(amount) * UNIT_SECONDS[unit.lower()]
    return total or None


class SuggestionView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _vote(self, interaction: discord.Interaction, emoji: str):
        msg = interaction.message
        for reaction in msg.reactions:
            if str(reaction.emoji) == emoji:
                async for u in reaction.users():
                    if u.id == interaction.user.id:
                        await msg.remove_reaction(emoji, interaction.user)
                        return await interaction.response.send_message(f"Removed your {emoji} vote.", ephemeral=True)
        await msg.add_reaction(emoji)
        await interaction.response.send_message(f"Voted {emoji}.", ephemeral=True)

    @discord.ui.button(emoji="👍", style=discord.ButtonStyle.secondary, custom_id="community:suggest_up")
    async def up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._vote(interaction, "👍")

    @discord.ui.button(emoji="👎", style=discord.ButtonStyle.secondary, custom_id="community:suggest_down")
    async def down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._vote(interaction, "👎")


class Community(commands.Cog):
    """Invite tracker, reminders, polls, suggestions, birthdays."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.invite_cache: dict[int, dict[str, int]] = {}  # guild_id -> {code: uses}

    async def cog_load(self):
        self.bot.add_view(SuggestionView())
        self.reminder_loop.start()
        self.poll_loop.start()
        self.birthday_loop.start()

    async def cog_unload(self):
        self.reminder_loop.cancel()
        self.poll_loop.cancel()
        self.birthday_loop.cancel()

    # ======================================================================
    # invite tracker
    # ======================================================================

    async def _snapshot(self, guild: discord.Guild):
        if not guild.me.guild_permissions.manage_guild:
            return
        try:
            invites = await guild.invites()
        except discord.HTTPException:
            return
        self.invite_cache[guild.id] = {inv.code: inv.uses or 0 for inv in invites}

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            await self._snapshot(guild)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        await self._snapshot(guild)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        self.invite_cache.setdefault(invite.guild.id, {})[invite.code] = invite.uses or 0

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite):
        self.invite_cache.get(invite.guild.id, {}).pop(invite.code, None)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        guild = member.guild
        before = self.invite_cache.get(guild.id, {})
        try:
            after_list = await guild.invites()
        except discord.HTTPException:
            return
        after = {inv.code: inv.uses or 0 for inv in after_list}
        self.invite_cache[guild.id] = after

        used_code = inviter_id = None
        for inv in after_list:
            if (inv.uses or 0) > before.get(inv.code, 0):
                used_code, inviter_id = inv.code, inv.inviter.id if inv.inviter else None
                break
        if used_code is None:
            vanity = discord.utils.find(lambda c: c not in before, after)
            if vanity:
                used_code = vanity

        await db.record_invite_join(guild.id, member.id, inviter_id, used_code)
        if inviter_id:
            kind = "fake" if (discord.utils.utcnow() - member.created_at).days < 3 else "regular"
            await db.add_invite_credit(guild.id, inviter_id, kind=kind)

        cfg = await db.get_guild_config(guild.id)
        log_id = cfg["welcome_channel_id"] if cfg else None
        if log_id:
            ch = guild.get_channel(log_id)
            if ch and inviter_id:
                inviter = guild.get_member(inviter_id)
                try:
                    counts = await db.get_invite_counts(guild.id, inviter_id)
                    total = counts["regular"] - counts["leaves"] - counts["fake"] + counts["bonus"]
                    await ch.send(f"📨 {member.mention} was invited by **{inviter or inviter_id}** "
                                  f"(now **{total}** invite(s)).", allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.bot:
            return
        await db.record_invite_leave(member.guild.id, member.id)

    @commands.group(name="invites", invoke_without_command=True, aliases=["invite"],
                    description="See how many people a member has invited.")
    async def invites(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        member = member or ctx.author
        counts = await db.get_invite_counts(ctx.guild.id, member.id)
        total = counts["regular"] - counts["leaves"] - counts["fake"] + counts["bonus"]
        embed = discord.Embed(title=f"Invites — {member}", color=discord.Color.blurple())
        embed.add_field(name="Total", value=str(total))
        embed.add_field(name="Regular", value=str(counts["regular"]))
        embed.add_field(name="Left", value=str(counts["leaves"]))
        embed.add_field(name="Fake", value=str(counts["fake"]))
        embed.add_field(name="Bonus", value=str(counts["bonus"]))
        who = await db.get_inviter_of(ctx.guild.id, member.id)
        if who and who["inviter_id"]:
            embed.set_footer(text=f"Invited by {ctx.guild.get_member(who['inviter_id']) or who['inviter_id']}")
        await ctx.send(embed=embed)

    @invites.command(name="leaderboard", aliases=["lb", "top"], description="Top inviters in this server.")
    async def invites_leaderboard(self, ctx: commands.Context):
        rows = await db.get_invite_leaderboard(ctx.guild.id)
        if not rows:
            return await ctx.send("Nobody has invited anyone here yet.")
        lines = [f"**{i}.** <@{r['inviter_id']}> — **{r['total']}**" for i, r in enumerate(rows, 1)]
        await ctx.send(embed=discord.Embed(title="Invite leaderboard", description="\n".join(lines),
                                           color=discord.Color.gold()))

    @invites.command(name="bonus", description="Grant or set bonus invites for a member.", extras={"perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def invites_bonus(self, ctx: commands.Context, member: discord.Member, amount: int):
        await db.set_bonus_invites(ctx.guild.id, member.id, amount)
        await style.ok(ctx, f"{member.mention}'s bonus invites set to **{amount}**.")

    @invites.command(name="log", description="Channel for invite-join announcements (reuses the welcome channel setting).")
    @commands.has_permissions(manage_guild=True)
    async def invites_log(self, ctx: commands.Context):
        await ctx.send("Invite-join announcements post in whatever channel is set with `welcome channel #channel`.")

    # ======================================================================
    # reminders
    # ======================================================================

    @commands.command(name="remind", aliases=["remindme", "reminder"],
                      description="Remind yourself later: ,remind 1h30m check the oven")
    async def remind(self, ctx: commands.Context, *, when_and_text: str):
        match = DURATION_RE.search(when_and_text)
        if not match:
            return await ctx.send("Give me a time first, like `,remind 2h take the bread out`.")
        seconds = parse_duration(when_and_text[:match.end()])
        text = when_and_text[match.end():].strip(" ,:-") or "(no message)"
        if not seconds or seconds < 10:
            return await ctx.send("That's too short — try at least 10 seconds.")
        if seconds > 365 * 86400:
            return await ctx.send("That's too far out — max is one year.")
        remind_at = time.time() + seconds
        rid = await db.add_reminder(ctx.author.id, ctx.channel.id, ctx.guild.id if ctx.guild else None, remind_at, text)
        await ctx.send(f"⏰ Okay, I'll remind you <t:{int(remind_at)}:R> (#{rid}).")

    @commands.command(name="reminders", description="List your pending reminders.")
    async def reminders_list(self, ctx: commands.Context):
        rows = await db.list_reminders(ctx.author.id)
        if not rows:
            return await ctx.send("You have no pending reminders.")
        lines = [f"**#{r['id']}** <t:{int(r['remind_at'])}:R> — {r['text'][:80]}" for r in rows[:15]]
        await ctx.send("\n".join(lines))

    @commands.command(name="delreminder", aliases=["cancelreminder"], description="Cancel a reminder by its ID.")
    async def delreminder(self, ctx: commands.Context, reminder_id: int):
        n = await db.cancel_reminder(ctx.author.id, reminder_id)
        await style.ok(ctx, "Cancelled." if n else "No pending reminder with that ID.")

    @tasks.loop(seconds=20)
    async def reminder_loop(self):
        try:
            due = await db.due_reminders(time.time())
        except Exception:
            return
        for r in due:
            channel = self.bot.get_channel(r["channel_id"]) if r["channel_id"] else None
            text = f"⏰ <@{r['user_id']}> reminder: {r['text']}"
            try:
                if channel:
                    await channel.send(text, allowed_mentions=discord.AllowedMentions(users=True))
                else:
                    raise discord.HTTPException(None, "no channel")  # fall through to DM
            except (discord.HTTPException, AttributeError):
                try:
                    user = self.bot.get_user(r["user_id"]) or await self.bot.fetch_user(r["user_id"])
                    await user.send(f"⏰ Reminder: {r['text']}")
                except discord.HTTPException:
                    pass

    @reminder_loop.before_loop
    async def _before_reminders(self):
        await self.bot.wait_until_ready()

    # ======================================================================
    # polls
    # ======================================================================

    @commands.command(name="poll", description="Make a reaction poll. Use | between options, or none for yes/no. "
                                                "Add a duration like 10m at the end to auto-close it.")
    async def poll(self, ctx: commands.Context, *, body: str):
        duration = None
        dur_match = re.search(r"\s+(\d+\s*[smhdw])\s*$", body, re.IGNORECASE)
        if dur_match and parse_duration(dur_match.group(1)):
            duration = parse_duration(dur_match.group(1))
            body = body[:dur_match.start()]

        parts = [p.strip() for p in body.split("|") if p.strip()]
        question, options = parts[0], parts[1:]
        if len(options) > 10:
            return await ctx.send("At most 10 options.")

        embed = discord.Embed(title="📊 " + question, color=discord.Color.blurple())
        if options:
            embed.description = "\n".join(f"{NUMBER_EMOJI[i]} {opt}" for i, opt in enumerate(options))
        if duration:
            embed.set_footer(text=f"Poll closes <t:{int(time.time() + duration)}:R>".replace("<t:", "").replace(":R>", "") or "")
            embed.timestamp = discord.utils.utcnow() + datetime.timedelta(seconds=duration)
            embed.set_footer(text="Closes")
        embed.set_author(name=str(ctx.author), icon_url=ctx.author.display_avatar.url)
        msg = await ctx.send(embed=embed)
        emojis = NUMBER_EMOJI[:len(options)] if options else ["👍", "👎", "🤷"]
        for e in emojis:
            await msg.add_reaction(e)
        await db.add_poll(ctx.guild.id, ctx.channel.id, msg.id, question, json.dumps(options),
                          ctx.author.id, time.time() + duration if duration else None)
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass

    @tasks.loop(seconds=30)
    async def poll_loop(self):
        try:
            due = await db.due_polls(time.time())
        except Exception:
            return
        for p in due:
            await db.close_poll(p["id"])
            channel = self.bot.get_channel(p["channel_id"])
            if channel is None:
                continue
            try:
                msg = await channel.fetch_message(p["message_id"])
            except discord.HTTPException:
                continue
            options = json.loads(p["options"])
            emojis = NUMBER_EMOJI[:len(options)] if options else ["👍", "👎", "🤷"]
            counts = {}
            for reaction in msg.reactions:
                if str(reaction.emoji) in emojis:
                    counts[str(reaction.emoji)] = max(reaction.count - 1, 0)
            if counts:
                winner_emoji = max(counts, key=counts.get)
                idx = emojis.index(winner_emoji)
                winner = options[idx] if options else {"👍": "Yes", "👎": "No", "🤷": "Unsure"}[winner_emoji]
                result = f"🏁 **Poll closed.** Winner: **{winner}** with {counts[winner_emoji]} vote(s)."
            else:
                result = "🏁 **Poll closed.** No votes were cast."
            try:
                await msg.reply(result, mention_author=False)
            except discord.HTTPException:
                pass

    @poll_loop.before_loop
    async def _before_polls(self):
        await self.bot.wait_until_ready()

    # ======================================================================
    # suggestions
    # ======================================================================

    @commands.group(name="suggest", invoke_without_command=True, description="Submit a suggestion for this server.")
    async def suggest(self, ctx: commands.Context, *, content: str):
        cfg = await db.get_suggestion_config(ctx.guild.id)
        channel_id = cfg["channel_id"] if cfg else None
        channel = ctx.guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            return await ctx.send("No suggestions channel is set. An admin can run `suggest channel #channel`.")
        local_id = await db.add_suggestion(ctx.guild.id, ctx.author.id, content)
        embed = discord.Embed(description=content, color=discord.Color.blurple())
        embed.set_author(name=f"Suggestion #{local_id} — {ctx.author}", icon_url=ctx.author.display_avatar.url)
        try:
            msg = await channel.send(embed=embed, view=SuggestionView())
        except discord.HTTPException:
            return await ctx.send("I can't post in the suggestions channel.")
        await db.set_suggestion_message(ctx.guild.id, local_id, msg.id)
        try:
            await ctx.message.add_reaction("✅")
        except discord.HTTPException:
            pass

    @suggest.command(name="channel", description="Set the suggestions channel.", extras={"perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def suggest_channel(self, ctx: commands.Context, channel: discord.TextChannel):
        await db.set_suggestion_channel(ctx.guild.id, channel.id)
        await style.ok(ctx, f"Suggestions go to {channel.mention}.")

    @suggest.command(name="approve", aliases=["accept"], description="Mark a suggestion approved.", extras={"perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def suggest_approve(self, ctx: commands.Context, local_id: int, *, reason: Optional[str] = None):
        await self._resolve_suggestion(ctx, local_id, "approved", reason)

    @suggest.command(name="deny", aliases=["reject"], description="Mark a suggestion denied.", extras={"perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def suggest_deny(self, ctx: commands.Context, local_id: int, *, reason: Optional[str] = None):
        await self._resolve_suggestion(ctx, local_id, "denied", reason)

    async def _resolve_suggestion(self, ctx, local_id, status, reason):
        row = await db.get_suggestion(ctx.guild.id, local_id)
        if not row:
            return await ctx.send("No suggestion with that ID.")
        await db.set_suggestion_status(ctx.guild.id, local_id, status)
        cfg = await db.get_suggestion_config(ctx.guild.id)
        channel = ctx.guild.get_channel(cfg["channel_id"]) if cfg else None
        emoji = "✅" if status == "approved" else "❌"
        if channel and row["message_id"]:
            try:
                msg = await channel.fetch_message(row["message_id"])
                embed = msg.embeds[0] if msg.embeds else discord.Embed(description=row["content"])
                embed.color = discord.Color.green() if status == "approved" else discord.Color.red()
                embed.add_field(name=f"{emoji} {status.title()} by {ctx.author}",
                                value=reason or "No reason given.", inline=False)
                await msg.edit(embed=embed, view=None)
            except discord.HTTPException:
                pass
        await ctx.send(f"{emoji} Suggestion #{local_id} marked **{status}**.")

    # ======================================================================
    # birthdays
    # ======================================================================

    @commands.group(name="birthday", invoke_without_command=True, aliases=["bday"],
                    description="Set your birthday so the server can celebrate it with you.")
    async def birthday(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        member = member or ctx.author
        row = await db.get_birthday(ctx.guild.id, member.id)
        if not row:
            return await ctx.send(f"{'You haven' + chr(39) + 't' if member == ctx.author else member.display_name + ' hasn' + chr(39) + 't'} set a birthday. "
                                  f"Use `birthday set MM-DD` (year optional).")
        when = f"{MONTH_NAMES[row['month']]} {row['day']}" + (f", {row['year']}" if row["year"] else "")
        await ctx.send(f"🎂 {member.mention}'s birthday is **{when}**.", allowed_mentions=discord.AllowedMentions.none())

    @birthday.command(name="set", description="Set your birthday: birthday set MM-DD (year optional, e.g. MM-DD-YYYY).")
    async def birthday_set(self, ctx: commands.Context, date: str):
        parts = re.split(r"[-/]", date.strip())
        try:
            if len(parts) == 2:
                month, day, year = int(parts[0]), int(parts[1]), None
            elif len(parts) == 3:
                month, day, year = int(parts[0]), int(parts[1]), int(parts[2])
            else:
                raise ValueError
            datetime.date(year or 2000, month, day)
        except ValueError:
            return await ctx.send("Use `MM-DD` or `MM-DD-YYYY`, e.g. `07-12` or `07-12-2003`.")
        if year and not (1900 <= year <= datetime.date.today().year):
            return await ctx.send("That year doesn't look right.")
        await db.set_birthday(ctx.guild.id, ctx.author.id, month, day, year)
        await ctx.send(f"🎂 Saved — **{MONTH_NAMES[month]} {day}**.")

    @birthday.command(name="remove", aliases=["clear"], description="Remove your saved birthday.")
    async def birthday_remove(self, ctx: commands.Context):
        n = await db.remove_birthday(ctx.guild.id, ctx.author.id)
        await style.ok(ctx, "Removed." if n else "You don't have one saved.")

    @birthday.command(name="upcoming", description="Show the next birthdays coming up in this server.")
    async def birthday_upcoming(self, ctx: commands.Context):
        rows = await db.upcoming_birthdays(ctx.guild.id, limit=100)
        if not rows:
            return await ctx.send("No birthdays saved yet.")
        today = datetime.date.today()

        def days_until(m, d):
            this_year = datetime.date(today.year, m, d) if (m, d) != (2, 29) else datetime.date(today.year, 2, 28)
            if this_year < today:
                this_year = this_year.replace(year=today.year + 1)
            return (this_year - today).days

        rows = sorted(rows, key=lambda r: days_until(r["month"], r["day"]))[:15]
        lines = [f"**{MONTH_NAMES[r['month']]} {r['day']}** — <@{r['user_id']}>" for r in rows]
        await ctx.send(embed=discord.Embed(title="🎂 Upcoming birthdays", description="\n".join(lines),
                                           color=discord.Color.blurple()))

    @birthday.command(name="channel", description="Channel for birthday announcements.", extras={"perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def birthday_channel(self, ctx: commands.Context, channel: discord.TextChannel):
        await db.set_birthday_config(ctx.guild.id, channel_id=channel.id)
        await style.ok(ctx, f"Birthdays will be announced in {channel.mention}.")

    @birthday.command(name="role", description="Role given to the birthday member for the day (optional).", extras={"perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def birthday_role(self, ctx: commands.Context, role: Optional[discord.Role] = None):
        await db.set_birthday_config(ctx.guild.id, role_id=role.id if role else None)
        await style.ok(ctx, f"{role.mention} will be given on someone's birthday." if role else "Birthday role disabled.")

    @tasks.loop(hours=1)
    async def birthday_loop(self):
        now = datetime.datetime.utcnow()
        if now.hour != 9:  # once a day, 9am UTC
            return
        today_key = now.strftime("%Y-%m-%d")
        for guild in self.bot.guilds:
            try:
                cfg = await db.get_birthday_config(guild.id)
                if not cfg or not cfg["channel_id"] or cfg["last_announced"] == today_key:
                    continue
                ids = await db.get_birthdays_on(guild.id, now.month, now.day)
                if not ids:
                    await db.set_birthday_config(guild.id, last_announced=today_key)
                    continue
                channel = guild.get_channel(cfg["channel_id"])
                role = guild.get_role(cfg["role_id"]) if cfg["role_id"] else None
                todays = set(ids)
                if role:
                    # take the role off anyone still wearing it whose birthday isn't today
                    for member in list(role.members):
                        if member.id not in todays:
                            try:
                                await member.remove_roles(role, reason="Birthday over")
                            except discord.HTTPException:
                                pass
                for uid in ids:
                    member = guild.get_member(uid)
                    if not member:
                        continue
                    if channel:
                        try:
                            await channel.send(f"🎂 Happy birthday, {member.mention}! 🎉")
                        except discord.HTTPException:
                            pass
                    if role and role not in member.roles:
                        try:
                            await member.add_roles(role, reason="Birthday")
                        except discord.HTTPException:
                            pass
                await db.set_birthday_config(guild.id, last_announced=today_key)
            except Exception:
                _log.exception("birthday loop failed for guild %s", guild.id)

    @birthday_loop.before_loop
    async def _before_birthdays(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(Community(bot))
