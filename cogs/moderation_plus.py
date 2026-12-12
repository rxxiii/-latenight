"""
Extra moderation / server-management commands (prefix commands).

Purges:   botpurge, selfpurge, purgeuser, purgelinks, purgeimages, purgecontains
Channels: hide, unhide, topic
Voice:    drag, moveall, deport
Records:  auditlog, roleaudit, hbanlist, hbclear, untimeoutall
Server:   tag add|del|list|<name>, emoji add|remove|info, steal, setme
"""

import re

import aiohttp
import discord
from discord.ext import commands

from cogs import style

from database import db
from cogs.fakeperms import fake_or_real_permission

COLOR = 0x2B2D31
LINK_RE = re.compile(r"https?://\S+", re.I)
CUSTOM_EMOJI_RE = re.compile(r"<(a?):(\w+):(\d+)>")

DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "ban_members",
             "kick_members", "manage_webhooks", "mention_everyone", "moderate_members")


class ModerationPlus(commands.Cog):
    """More moderation tools."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        return ctx.guild is not None

    # ---------- purges ----------

    async def _purge(self, ctx: commands.Context, amount: int, check=None):
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
        deleted = await ctx.channel.purge(limit=amount, check=check, before=ctx.message)
        await ctx.send(f"🧹 Deleted {len(deleted)} message(s).", delete_after=4)

    @commands.command(name="botpurge", aliases=["bp"])
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def botpurge(self, ctx: commands.Context, amount: commands.Range[int, 1, 500] = 50):
        """Delete bot messages (and messages that look like commands) from the last N messages."""
        prefixes = tuple(p for p in await self.bot.get_prefix(ctx.message) if p and not p.startswith("<@"))
        await self._purge(ctx, amount, lambda m: m.author.bot or (prefixes and m.content.startswith(prefixes)))

    @commands.command(name="selfpurge", aliases=["sp"])
    @commands.bot_has_permissions(manage_messages=True)
    async def selfpurge(self, ctx: commands.Context, amount: commands.Range[int, 1, 500] = 50):
        """Delete your own recent messages in this channel."""
        await self._purge(ctx, amount, lambda m: m.author == ctx.author)

    @commands.command(name="purgeuser")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgeuser(self, ctx: commands.Context, member: discord.User, amount: commands.Range[int, 1, 500] = 50):
        """Delete one person's messages from the last N messages."""
        await self._purge(ctx, amount, lambda m: m.author.id == member.id)

    @commands.command(name="purgelinks")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgelinks(self, ctx: commands.Context, amount: commands.Range[int, 1, 500] = 50):
        """Delete messages containing links."""
        await self._purge(ctx, amount, lambda m: bool(LINK_RE.search(m.content)))

    @commands.command(name="purgeimages")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgeimages(self, ctx: commands.Context, amount: commands.Range[int, 1, 500] = 50):
        """Delete messages with attachments or embeds."""
        await self._purge(ctx, amount, lambda m: bool(m.attachments or m.embeds))

    @commands.command(name="purgecontains")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgecontains(self, ctx: commands.Context, text: str, amount: commands.Range[int, 1, 500] = 50):
        """Delete messages containing some text (quote it if it has spaces)."""
        needle = text.lower()
        await self._purge(ctx, amount, lambda m: needle in m.content.lower())

    # ---------- channels ----------

    async def _set_visibility(self, ctx, channel, visible):
        channel = channel or ctx.channel
        overwrite = channel.overwrites_for(ctx.guild.default_role)
        overwrite.view_channel = None if visible else False
        await channel.set_permissions(ctx.guild.default_role, overwrite=overwrite, reason=f"{ctx.author}: {'unhide' if visible else 'hide'}")
        await style.ok(ctx, f"{'Unhid' if visible else 'Hid'} {channel.mention} {'for' if visible else 'from'} @everyone.")

    @commands.command(name="hide")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def hide(self, ctx: commands.Context, channel: discord.abc.GuildChannel = None):
        """Hide a channel from @everyone."""
        await self._set_visibility(ctx, channel, False)

    @commands.command(name="unhide")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def unhide(self, ctx: commands.Context, channel: discord.abc.GuildChannel = None):
        """Make a hidden channel visible to @everyone again."""
        await self._set_visibility(ctx, channel, True)

    @commands.command(name="topic")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def topic(self, ctx: commands.Context, channel: discord.TextChannel = None, *, text: str = None):
        """Set (or clear, with no text) a channel's topic."""
        channel = channel or ctx.channel
        await channel.edit(topic=text, reason=f"{ctx.author}: topic")
        await style.ok(ctx, f"Topic for {channel.mention} {'updated' if text else 'cleared'}.")

    # ---------- voice ----------

    # NOTE: these three use has_guild_permissions / bot_has_guild_permissions,
    # NOT has_permissions / bot_has_permissions. move_members is a voice-only
    # permission, and discord.py's TextChannel.permissions_for() unconditionally
    # strips every voice permission from the result (even for an Administrator)
    # since text channels have no voice permissions to speak of. Since these
    # commands are always typed in a text channel, the channel-resolved check
    # (has_permissions/bot_has_permissions) would ALWAYS fail here regardless
    # of the bot's or author's real permissions. has_guild_permissions checks
    # guild_permissions directly, which isn't affected by this.
    @commands.command(name="drag")
    @commands.has_guild_permissions(move_members=True)
    @commands.bot_has_guild_permissions(move_members=True)
    async def drag(self, ctx: commands.Context, members: commands.Greedy[discord.Member], channel: discord.VoiceChannel = None):
        """Move one or more members into a voice channel (yours by default)."""
        if not members:
            return await ctx.send("Mention at least one member to drag.")
        target = channel or (ctx.author.voice.channel if ctx.author.voice else None)
        if target is None:
            return await ctx.send("Join a voice channel or name one.")
        moved, skipped = [], []
        for member in members:
            if member.voice is None:
                skipped.append(member.display_name)
                continue
            try:
                await member.move_to(target, reason=f"{ctx.author}: drag")
                moved.append(member.mention)
            except discord.HTTPException:
                skipped.append(member.display_name)
        if not moved:
            return await ctx.send(
                f"Nobody was moved — not in voice: {', '.join(skipped)}." if skipped else "Nobody was moved."
            )
        text = f"Moved {', '.join(moved)} to {target.mention}."
        if skipped:
            text += f" Not in voice (skipped): {', '.join(skipped)}."
        await style.ok(ctx, text)

    @commands.command(name="moveall")
    @commands.has_guild_permissions(move_members=True)
    @commands.bot_has_guild_permissions(move_members=True)
    async def moveall(self, ctx: commands.Context, source: discord.VoiceChannel, target: discord.VoiceChannel):
        """Move everyone from one voice channel to another."""
        moved = 0
        for member in list(source.members):
            try:
                await member.move_to(target, reason=f"{ctx.author}: moveall")
                moved += 1
            except discord.HTTPException:
                pass
        await style.ok(ctx, f"Moved {moved} member(s) to {target.mention}.")

    @commands.command(name="deport")
    @commands.has_guild_permissions(move_members=True)
    @commands.bot_has_guild_permissions(move_members=True)
    async def deport(self, ctx: commands.Context, member: discord.Member):
        """Disconnect a member from voice."""
        if member.voice is None:
            return await ctx.send(f"{member.display_name} isn't in a voice channel.")
        await member.move_to(None, reason=f"{ctx.author}: deport")
        await style.ok(ctx, f"Disconnected {member.mention} from voice.")

    # ---------- records / safety ----------

    @commands.command(name="auditlog")
    @commands.has_permissions(view_audit_log=True)
    @commands.bot_has_permissions(view_audit_log=True)
    async def auditlog(self, ctx: commands.Context, limit: commands.Range[int, 1, 25] = 10):
        """Show recent audit log entries."""
        lines = []
        async for entry in ctx.guild.audit_logs(limit=limit):
            when = discord.utils.format_dt(entry.created_at, "R")
            action = entry.action.name.replace("_", " ")
            target = getattr(entry.target, "mention", None) or str(entry.target)
            lines.append(f"{when} — **{entry.user}** · {action} · {target}"[:200])
        await ctx.send(embed=discord.Embed(title="Audit log", description="\n".join(lines) or "Nothing found.", color=COLOR),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="roleaudit")
    @commands.has_permissions(manage_roles=True)
    async def roleaudit(self, ctx: commands.Context):
        """List members (not bots) holding roles with dangerous permissions."""
        flagged = []
        for member in ctx.guild.members:
            if member.bot or member.id == ctx.guild.owner_id:
                continue
            perms = [p for p in DANGEROUS if getattr(member.guild_permissions, p)]
            if perms:
                flagged.append(f"{member.mention} — {', '.join(perms[:4])}{'…' if len(perms) > 4 else ''}")
        text = "\n".join(flagged[:25]) or "No members hold dangerous permissions."
        extra = f"\n…and {len(flagged) - 25} more." if len(flagged) > 25 else ""
        await ctx.send(embed=discord.Embed(title="Role audit", description=text + extra, color=COLOR),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="hbanlist")
    @commands.has_permissions(ban_members=True)
    async def hbanlist(self, ctx: commands.Context):
        """List hardbanned users (same as `hardban list`)."""
        rows = await db.get_hardbans(ctx.guild.id)
        if not rows:
            return await ctx.send("No one is hardbanned here.")
        lines = [f"`{r['user_id']}` — {r['reason'] or 'No reason provided'}" for r in rows]
        await ctx.send(embed=discord.Embed(title=f"Hardbans ({len(rows)})", description="\n".join(lines)[:4000], color=discord.Color.red()))

    @commands.command(name="hbclear")
    @commands.has_permissions(administrator=True)
    async def hbclear(self, ctx: commands.Context):
        """Forget every hardban (users stay banned until you unban them)."""
        removed = await db.clear_hardbans(ctx.guild.id)
        await style.ok(ctx, f"Cleared {removed} hardban record(s). Those users are still banned — use `unban <id>` to lift them.")

    @commands.command(name="untimeoutall")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def untimeoutall(self, ctx: commands.Context):
        """Remove every active timeout in the server."""
        now = discord.utils.utcnow()
        count = 0
        for member in ctx.guild.members:
            if member.timed_out_until and member.timed_out_until > now:
                try:
                    await member.timeout(None, reason=f"{ctx.author}: untimeoutall")
                    count += 1
                except discord.HTTPException:
                    pass
        await style.ok(ctx, f"Removed {count} timeout(s).")

    @commands.command(name="setme")
    @commands.has_permissions(manage_guild=True)
    async def setme(self, ctx: commands.Context, *, name: str = None):
        """Change the bot's nickname in this server (blank resets it)."""
        await ctx.guild.me.edit(nick=name)
        await style.ok(ctx, "Nickname updated.")

    # ---------- tags ----------

    @commands.group(name="tag", invoke_without_command=True)
    async def tag(self, ctx: commands.Context, *, name: str):
        """Show a saved snippet: `tag <name>`."""
        row = await db.get_tag(ctx.guild.id, name.strip())
        if row is None:
            return await ctx.send(f"No tag called `{name}`. See `tag list`.")
        await ctx.send(row["content"], allowed_mentions=discord.AllowedMentions.none())

    @tag.command(name="add", aliases=["create", "set"])
    @commands.has_permissions(manage_messages=True)
    async def tag_add(self, ctx: commands.Context, name: str, *, content: str):
        """Save a snippet (quote the name if it has spaces)."""
        await db.set_tag(ctx.guild.id, name, content[:1900], ctx.author.id)
        await style.ok(ctx, f"Saved tag `{name.lower()}`.")

    @tag.command(name="del", aliases=["delete", "remove"])
    @commands.has_permissions(manage_messages=True)
    async def tag_del(self, ctx: commands.Context, *, name: str):
        """Delete a snippet."""
        removed = await db.delete_tag(ctx.guild.id, name.strip())
        await style.ok(ctx, "Deleted.") if removed else await ctx.send(f"No tag called `{name}`.")

    @tag.command(name="list")
    async def tag_list(self, ctx: commands.Context):
        """List saved snippets."""
        names = await db.list_tags(ctx.guild.id)
        await ctx.send(", ".join(f"`{n}`" for n in names)[:1900] if names else "No tags yet.")

    # ---------- emoji ----------

    @commands.group(name="emoji", invoke_without_command=True)
    async def emoji(self, ctx: commands.Context):
        """Manage server emoji: add / remove / info."""
        await ctx.send("Use `emoji add <name> [image url]` (or attach an image), `emoji remove <emoji>`, `emoji info <emoji>`.")

    @emoji.command(name="add")
    @commands.has_permissions(manage_expressions=True)
    @commands.bot_has_permissions(manage_expressions=True)
    async def emoji_add(self, ctx: commands.Context, name: str, url: str = None):
        """Add an emoji from an image URL, an attachment, or by copying a custom emoji."""
        match = CUSTOM_EMOJI_RE.fullmatch(name)
        if match:  # `emoji add <:other:123>` copies it
            animated, name, emoji_id = match.group(1) == "a", match.group(2), match.group(3)
            url = f"https://cdn.discordapp.com/emojis/{emoji_id}.{'gif' if animated else 'png'}"
        elif url is None and ctx.message.attachments:
            url = ctx.message.attachments[0].url
        if not url:
            return await ctx.send("Give me an image URL, attach an image, or paste a custom emoji.")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return await ctx.send("Couldn't download that image.")
                    data = await resp.read()
        except aiohttp.ClientError:
            return await ctx.send("Couldn't download that image.")
        if len(data) > 256 * 1024:
            return await ctx.send("Emoji images must be under 256 KB.")
        try:
            created = await ctx.guild.create_custom_emoji(name=name[:32], image=data, reason=f"{ctx.author}: emoji add")
        except discord.HTTPException as exc:
            return await style.err(ctx, f"Discord refused: {exc}")
        await style.ok(ctx, f"Added {created} as `{created.name}`.")

    @emoji.command(name="remove", aliases=["delete"])
    @commands.has_permissions(manage_expressions=True)
    @commands.bot_has_permissions(manage_expressions=True)
    async def emoji_remove(self, ctx: commands.Context, emoji: discord.Emoji):
        """Delete a server emoji."""
        if emoji.guild_id != ctx.guild.id:
            return await ctx.send("That emoji isn't from this server.")
        await emoji.delete(reason=f"{ctx.author}: emoji remove")
        await style.ok(ctx, f"Deleted `{emoji.name}`.")

    @emoji.command(name="info")
    async def emoji_info(self, ctx: commands.Context, emoji: discord.Emoji):
        """Show details about a custom emoji."""
        embed = discord.Embed(title=emoji.name, color=COLOR)
        embed.set_image(url=emoji.url)
        embed.add_field(name="ID", value=str(emoji.id))
        embed.add_field(name="Animated", value="yes" if emoji.animated else "no")
        embed.add_field(name="Created", value=discord.utils.format_dt(emoji.created_at, "R"))
        await ctx.send(embed=embed)

    @commands.command(name="steal")
    @commands.has_permissions(manage_expressions=True)
    @commands.bot_has_permissions(manage_expressions=True)
    async def steal(self, ctx: commands.Context, *, name: str = None):
        """Reply to a message with up to 50 custom emojis (in its text,
        and/or as reactions on it) to add all of them to this server in one
        go. Every one is named after this server's Custom Vanity URL
        (Server Settings -> boost perks, e.g. `/ima` -> `ima`). Pass your
        own name to use that instead."""
        ref = ctx.message.reference
        if not ref:
            return await style.err(ctx, "Reply to a message that has the emoji(s) you want to steal.")

        source = ref.resolved
        if not isinstance(source, discord.Message):
            try:
                source = await ctx.channel.fetch_message(ref.message_id)
            except discord.HTTPException:
                return await style.err(ctx, "Couldn't find the message you replied to.")

        # Collect every custom emoji in the message text, in order, then any
        # custom emoji reactions not already found in the text. Dedupe by ID.
        found: list[tuple[bool, str]] = []
        seen: set[str] = set()
        for m in CUSTOM_EMOJI_RE.finditer(source.content or ""):
            animated, eid = m.group(1) == "a", m.group(3)
            if eid not in seen:
                seen.add(eid)
                found.append((animated, eid))
        for reaction in source.reactions:
            e = reaction.emoji
            if isinstance(e, (discord.Emoji, discord.PartialEmoji)) and getattr(e, "id", None):
                eid = str(e.id)
                if eid not in seen:
                    seen.add(eid)
                    found.append((e.animated, eid))

        if not found:
            return await style.err(ctx, "I couldn't find a custom emoji in that message, or as a reaction on it.")

        if len(found) > 50:
            return await style.err(ctx, f"That message has {len(found)} custom emojis — I can only steal up to 50 at once.")

        if name:
            base = name
        else:
            # The server's actual Custom Vanity URL (Discord's own boost
            # perk, Server Settings -> Enhance -> Custom Invite Link).
            vanity = ctx.guild.vanity_url_code
            if not vanity:
                try:
                    invite = await ctx.guild.vanity_invite()
                    vanity = invite.code if invite else None
                except (discord.Forbidden, discord.HTTPException):
                    vanity = None
            if not vanity:
                return await style.err(
                    ctx,
                    "This server doesn't have a Custom Vanity URL set — "
                    "run `,steal <name>` to give it a name yourself.",
                )
            # Strip any "discord.gg/", ".gg/", or leading "/" so "/ima",
            # ".gg/ima", and "discord.gg/ima" all become just "ima".
            base = re.sub(r"^(?:https?://)?(?:discord\.gg|\.gg)?/*", "", vanity.strip(), flags=re.I)

        base = re.sub(r"[^A-Za-z0-9_]", "_", base).strip("_") or "emoji"
        new_name = base[:32]
        if len(new_name) < 2:
            new_name = (new_name + "__")[:2]

        added, failed = [], []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            for animated, eid in found:
                # Every stolen emoji gets the same name — Discord allows
                # duplicate emoji names within a guild, so no number needed.

                url = f"https://cdn.discordapp.com/emojis/{eid}.{'gif' if animated else 'png'}"
                try:
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            failed.append(f"`{eid}` (couldn't download)")
                            continue
                        data = await resp.read()
                except aiohttp.ClientError:
                    failed.append(f"`{eid}` (couldn't download)")
                    continue
                if len(data) > 256 * 1024:
                    failed.append(f"`{eid}` (over 256 KB)")
                    continue

                try:
                    created = await ctx.guild.create_custom_emoji(
                        name=new_name, image=data, reason=f"{ctx.author}: steal"
                    )
                except discord.HTTPException as exc:
                    failed.append(f"`{new_name}` ({exc})")
                    continue
                added.append(str(created))

        if not added:
            return await style.err(ctx, "Couldn't add any of them:\n" + "\n".join(failed))

        msg = f"Stole {len(added)} emoji{'s' if len(added) != 1 else ''}: " + " ".join(added)
        if failed:
            msg += f"\n{len(failed)} failed: " + ", ".join(failed)
        await style.ok(ctx, msg)


async def setup(bot: commands.Bot):
    await bot.add_cog(ModerationPlus(bot))
