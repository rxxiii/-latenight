"""
Server tools (prefix commands):

    immune add|remove|list|reset      users/roles that moderation commands refuse to touch
    votekick / voteban  <member>      staff vote (aliases: vk, vb)
    channel create|remove|rename|sync
    thread rename|lock|unlock|add|remove
    autothread <#channel> | list      auto-create a thread under every message in a channel
"""

import discord
from discord.ext import commands

from database import db
from cogs.moderation import IMMUNE, hierarchy_ok
from cogs import style

COLOR = 0x2B2D31


class VoteView(discord.ui.View):
    def __init__(self, cog, ctx, target: discord.Member, action: str, needed: int):
        super().__init__(timeout=300)
        self.cog, self.ctx, self.target, self.action, self.needed = cog, ctx, target, action, needed
        self.voters: set[int] = set()
        self.done = False
        self.message: discord.Message | None = None

    def embed(self, footer: str | None = None) -> discord.Embed:
        embed = discord.Embed(
            title=f"Vote to {self.action} {self.target}",
            description=f"Staff: press the button to vote. **{len(self.voters)}/{self.needed}** votes needed.",
            color=COLOR,
        )
        embed.set_thumbnail(url=self.target.display_avatar.url)
        if footer:
            embed.set_footer(text=footer)
        return embed

    @discord.ui.button(label="Vote", style=discord.ButtonStyle.danger, emoji="🗳️")
    async def vote(self, interaction: discord.Interaction, button: discord.ui.Button):
        member = interaction.user
        allowed = member.guild_permissions.manage_messages or await db.is_staff_member(interaction.guild.id, member)
        if not allowed:
            return await interaction.response.send_message("Only staff can vote.", ephemeral=True)
        if member.id == self.target.id:
            return await interaction.response.send_message("You can't vote on yourself.", ephemeral=True)
        if member.id in self.voters:
            return await interaction.response.send_message("You already voted.", ephemeral=True)
        self.voters.add(member.id)

        if len(self.voters) < self.needed:
            return await interaction.response.edit_message(embed=self.embed(), view=self)

        self.done = True
        self.stop()
        for child in self.children:
            child.disabled = True
        reason = f"Vote {self.action} ({len(self.voters)} staff votes)"
        try:
            if self.action == "ban":
                await interaction.guild.ban(self.target, reason=reason, delete_message_seconds=0)
            else:
                await self.target.kick(reason=reason)
            result = f"✅ {self.target} was {'banned' if self.action == 'ban' else 'kicked'}."
        except discord.HTTPException:
            result = "❌ The vote passed, but I couldn't carry it out (check my permissions and role position)."
        await interaction.response.edit_message(embed=self.embed(result), view=self)

    async def on_timeout(self):
        if self.message and not self.done:
            for child in self.children:
                child.disabled = True
            try:
                await self.message.edit(embed=self.embed("Vote expired."), view=self)
            except discord.HTTPException:
                pass


class ServerTools(commands.Cog):
    """Immunity, staff votes, channel/thread tools, auto-threads."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.autothreads: dict[int, set[int]] = {}

    async def cog_load(self):
        for row in await db.get_immune():
            IMMUNE.setdefault(row["guild_id"], set()).add(row["target_id"])
        for guild_id in {g.id for g in self.bot.guilds}:
            self.autothreads[guild_id] = set(await db.get_autothreads(guild_id))

    async def cog_check(self, ctx: commands.Context) -> bool:
        return ctx.guild is not None

    # ---------- immune ----------

    @commands.group(name="immune", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def immune(self, ctx: commands.Context):
        """Users/roles that moderation commands will refuse to act on."""
        await ctx.invoke(self.immune_list)

    @immune.command(name="add")
    async def immune_add(self, ctx: commands.Context, target: discord.Member | discord.Role):
        """Make a user or role immune from moderation commands."""
        kind = "role" if isinstance(target, discord.Role) else "user"
        await db.add_immune(ctx.guild.id, target.id, kind)
        IMMUNE.setdefault(ctx.guild.id, set()).add(target.id)
        await ctx.send(f"🛡️ {target.mention} is now immune.", allowed_mentions=discord.AllowedMentions.none())

    @immune.command(name="remove")
    async def immune_remove(self, ctx: commands.Context, target: discord.Member | discord.Role):
        """Remove someone's immunity."""
        removed = await db.remove_immune(ctx.guild.id, target.id)
        IMMUNE.get(ctx.guild.id, set()).discard(target.id)
        await ctx.send("Removed." if removed else "They weren't immune.")

    @immune.command(name="list")
    async def immune_list(self, ctx: commands.Context):
        """Show who's immune."""
        rows = await db.get_immune(ctx.guild.id)
        if not rows:
            return await ctx.send("Nobody is immune.")
        lines = [f"<@&{r['target_id']}>" if r["kind"] == "role" else f"<@{r['target_id']}>" for r in rows]
        await ctx.send(embed=discord.Embed(title="Immune", description="\n".join(lines), color=COLOR),
                       allowed_mentions=discord.AllowedMentions.none())

    @immune.command(name="reset")
    async def immune_reset(self, ctx: commands.Context):
        """Remove all immunity."""
        await db.clear_immune(ctx.guild.id)
        IMMUNE.pop(ctx.guild.id, None)
        await style.ok(ctx, "Immunity cleared.")

    # ---------- staff votes ----------

    async def _start_vote(self, ctx: commands.Context, member: discord.Member, action: str, needed: int):
        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error)
        if member.bot:
            return await ctx.send("Use a normal kick/ban for bots.")
        view = VoteView(self, ctx, member, action, needed)
        view.message = await ctx.send(embed=view.embed(), view=view)

    @commands.command(name="votekick", aliases=["vk"])
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(kick_members=True)
    async def votekick(self, ctx: commands.Context, member: discord.Member, needed: commands.Range[int, 2, 10] = 3):
        """Start a staff vote to kick someone."""
        await self._start_vote(ctx, member, "kick", needed)

    @commands.command(name="voteban", aliases=["vb"])
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(ban_members=True)
    async def voteban(self, ctx: commands.Context, member: discord.Member, needed: commands.Range[int, 2, 10] = 3):
        """Start a staff vote to ban someone."""
        await self._start_vote(ctx, member, "ban", needed)

    # ---------- channels ----------

    @commands.group(name="channel", invoke_without_command=True)
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def channel(self, ctx: commands.Context):
        """Create, remove, rename or sync channels."""
        await ctx.send("Use `channel create <text|voice|category> <name>`, `channel remove <#ch>`, "
                       "`channel rename <#ch> <name>` or `channel sync <#ch>`.")

    @channel.command(name="create")
    async def channel_create(self, ctx: commands.Context, kind: str, *, name: str):
        """Create a text, voice or category channel."""
        kind = kind.lower()
        makers = {"text": ctx.guild.create_text_channel, "voice": ctx.guild.create_voice_channel,
                  "category": ctx.guild.create_category}
        if kind not in makers:
            return await ctx.send("Type must be `text`, `voice` or `category`.")
        created = await makers[kind](name, reason=f"{ctx.author}: channel create")
        await style.ok(ctx, f"Created {created.mention}.")

    @channel.command(name="remove", aliases=["delete"])
    async def channel_remove(self, ctx: commands.Context, channel: discord.abc.GuildChannel):
        """Delete a channel."""
        name = channel.name
        await channel.delete(reason=f"{ctx.author}: channel remove")
        if channel.id != ctx.channel.id:
            await ctx.send(f"🗑️ Deleted **{name}**.")

    @channel.command(name="rename")
    async def channel_rename(self, ctx: commands.Context, channel: discord.abc.GuildChannel, *, name: str):
        """Rename a channel."""
        await channel.edit(name=name, reason=f"{ctx.author}: channel rename")
        await style.ok(ctx, f"Renamed to **{name}**.")

    @channel.command(name="sync")
    async def channel_sync(self, ctx: commands.Context, channel: discord.abc.GuildChannel = None):
        """Sync a channel's permissions with its category."""
        channel = channel or ctx.channel
        if channel.category is None:
            return await ctx.send("That channel isn't in a category.")
        await channel.edit(sync_permissions=True, reason=f"{ctx.author}: channel sync")
        await style.ok(ctx, f"{channel.mention} now matches **{channel.category.name}**.")

    # ---------- threads ----------

    def _thread(self, ctx: commands.Context) -> discord.Thread | None:
        return ctx.channel if isinstance(ctx.channel, discord.Thread) else None

    @commands.group(name="thread", invoke_without_command=True)
    @commands.has_permissions(manage_threads=True)
    async def thread(self, ctx: commands.Context):
        """Manage the thread you're in: rename, lock, unlock, add, remove."""
        await ctx.send("Run these inside a thread: `thread rename <name>`, `thread lock`, `thread unlock`, "
                       "`thread add <@member>`, `thread remove <@member>`.")

    @thread.command(name="rename")
    async def thread_rename(self, ctx: commands.Context, *, name: str):
        """Rename this thread."""
        t = self._thread(ctx)
        if t is None:
            return await ctx.send("Run this inside a thread.")
        await t.edit(name=name[:100])
        await style.ok(ctx, "Renamed.")

    @thread.command(name="lock")
    async def thread_lock(self, ctx: commands.Context):
        """Lock this thread."""
        t = self._thread(ctx)
        if t is None:
            return await ctx.send("Run this inside a thread.")
        await ctx.send("🔒 Locking thread.")
        await t.edit(locked=True, archived=True)

    @thread.command(name="unlock")
    async def thread_unlock(self, ctx: commands.Context, thread: discord.Thread = None):
        """Unlock a thread."""
        t = thread or self._thread(ctx)
        if t is None:
            return await ctx.send("Name a thread or run this inside one.")
        await t.edit(locked=False, archived=False)
        await ctx.send("🔓 Thread unlocked.")

    @thread.command(name="add")
    async def thread_add(self, ctx: commands.Context, member: discord.Member):
        """Add a member to this thread."""
        t = self._thread(ctx)
        if t is None:
            return await ctx.send("Run this inside a thread.")
        await t.add_user(member)
        await style.ok(ctx, f"Added {member.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @thread.command(name="remove")
    async def thread_remove(self, ctx: commands.Context, member: discord.Member):
        """Remove a member from this thread."""
        t = self._thread(ctx)
        if t is None:
            return await ctx.send("Run this inside a thread.")
        await t.remove_user(member)
        await style.ok(ctx, f"Removed {member.mention}.", allowed_mentions=discord.AllowedMentions.none())

    # ---------- autothread ----------

    @commands.group(name="autothread", invoke_without_command=True)
    @commands.has_permissions(manage_channels=True)
    async def autothread(self, ctx: commands.Context, channel: discord.TextChannel = None):
        """Toggle auto-threads for a channel (a thread is opened under every message)."""
        channel = channel or ctx.channel
        enabled = await db.toggle_autothread(ctx.guild.id, channel.id)
        cache = self.autothreads.setdefault(ctx.guild.id, set())
        (cache.add if enabled else cache.discard)(channel.id)
        await ctx.send(f"Auto-threads in {channel.mention}: **{'on' if enabled else 'off'}**.")

    @autothread.command(name="list")
    async def autothread_list(self, ctx: commands.Context):
        """Channels with auto-threads."""
        ids = await db.get_autothreads(ctx.guild.id)
        await ctx.send(", ".join(f"<#{i}>" for i in ids) or "No auto-thread channels.")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or not isinstance(message.channel, discord.TextChannel):
            return
        if message.channel.id not in self.autothreads.get(message.guild.id, ()):
            return
        title = (message.clean_content or "Discussion").strip().splitlines()[0][:80] or "Discussion"
        try:
            await message.create_thread(name=title)
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(ServerTools(bot))
