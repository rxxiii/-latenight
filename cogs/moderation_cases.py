"""
Moderation case system and extra moderation tools (all prefix commands).

Cases:    case view|add|edit|remove|reset|last, cases, proof add|list|remove,
          reason, modhistory
Warns:    warnpunish add|remove|list  (escalation tiers: N warns -> action)
Silent:   smute, sunmute
Bans:     banrecent (pick recent joiners to ban from a menu)
Roles:    rolerestore (give back the roles a member had when they left)
Media:    sticker add|remove|list, emoji addmany, emoji cleanduplicates
Purges:   purgestartswith, purgeendswith, purgeafter, purgebefore,
          purgerole, purgementions
"""

import datetime
import hashlib
import json
import re
from typing import Optional

import aiohttp
import discord
from discord.ext import commands

from cogs import style

from database import db
from cogs.fakeperms import fake_or_real_permission
from cogs.moderation import hierarchy_ok, parse_duration

COLOR = 0x2B2D31
CUSTOM_EMOJI_RE = re.compile(r"<(a?):(\w+):(\d+)>")
CASE_ACTIONS = {
    "ban": "Ban", "kick": "Kick", "timeout": "Timeout", "untimeout": "Untimeout",
    "unban": "Unban", "warn": "Warn", "tempban": "Tempban", "softban": "Softban",
}
PUNISH_ACTIONS = ("timeout", "kick", "ban")


def _find_target(ctx: commands.Context):
    """Pull the targeted member/user out of a completed command's arguments."""
    for v in list(ctx.args) + list(ctx.kwargs.values()):
        if isinstance(v, (discord.Member, discord.User)):
            return v
    return None


def _find_reason(ctx: commands.Context) -> str:
    r = ctx.kwargs.get("reason")
    if isinstance(r, str) and r:
        return r
    strs = [a for a in ctx.args[2:] if isinstance(a, str)]
    return strs[-1] if strs else "No reason provided"


class BanRecentSelect(discord.ui.Select):
    def __init__(self, members: list[discord.Member]):
        options = [
            discord.SelectOption(
                label=m.display_name[:90], value=str(m.id),
                description=f"joined {m.joined_at.strftime('%H:%M:%S UTC')}",
            )
            for m in members[:25]
        ]
        super().__init__(placeholder="Select members to ban…", min_values=1, max_values=len(options), options=options)

    async def callback(self, interaction: discord.Interaction):
        view: "BanRecentView" = self.view
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message("Not your menu.", ephemeral=True)
        await interaction.response.defer()
        banned = 0
        for uid in self.values:
            try:
                await interaction.guild.ban(
                    discord.Object(id=int(uid)),
                    reason=f"{interaction.user}: banrecent", delete_message_seconds=3600,
                )
                banned += 1
            except discord.HTTPException:
                pass
        view.stop()
        await interaction.edit_original_response(content=f"🔨 Banned **{banned}** recent joiner(s).", view=None)


class BanRecentView(discord.ui.View):
    def __init__(self, author_id: int, members):
        super().__init__(timeout=120)
        self.author_id = author_id
        self.add_item(BanRecentSelect(members))


class ModerationCases(commands.Cog):
    """Case log, proof, warn escalation and assorted moderation extras."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        return ctx.guild is not None

    async def cog_load(self):
        # Also expose `role restore` inside the existing role group (prefix only).
        grp = self.bot.get_command("role")
        if isinstance(grp, commands.Group) and grp.get_command("restore") is None:
            try:
                sub = commands.Command(self.rolerestore.callback, name="restore", help=self.rolerestore.help)
                sub.cog = self
                commands.Group.add_command(grp, sub)  # prefix-only; skips the slash-command registration
            except Exception as e:
                print(f'[cases] role restore attach failed: {e!r}')

    async def cog_unload(self):
        grp = self.bot.get_command("role")
        if isinstance(grp, commands.Group):
            grp.remove_command("restore")

    # ---------- automatic case logging ----------

    @commands.Cog.listener()
    async def on_command_completion(self, ctx: commands.Context):
        if ctx.guild is None or ctx.command is None:
            return
        name = ctx.command.name
        if name not in CASE_ACTIONS:
            return
        target = _find_target(ctx)
        if target is None:
            return
        try:
            await db.case_add(ctx.guild.id, target.id, ctx.author.id, name, _find_reason(ctx))
            if name == "warn":
                await self._escalate(ctx, target)
        except Exception as e:
            print(f"[cases] failed to log case: {e!r}")

    async def _escalate(self, ctx: commands.Context, target):
        count = await db.count_warnings(ctx.guild.id, target.id)
        tiers = {r["count"]: r for r in await db.warn_punish_list(ctx.guild.id)}
        tier = tiers.get(count)
        if not tier or not isinstance(target, discord.Member):
            return
        reason = f"Auto-punish: reached {count} warnings"
        try:
            if tier["action"] == "timeout":
                await target.timeout(datetime.timedelta(minutes=max(1, tier["minutes"] or 10)), reason=reason)
            elif tier["action"] == "kick":
                await target.kick(reason=reason)
            elif tier["action"] == "ban":
                await target.ban(reason=reason)
        except discord.HTTPException:
            return
        await db.case_add(ctx.guild.id, target.id, self.bot.user.id, tier["action"], reason)
        await ctx.send(f"⚖️ **{target.display_name}** reached **{count}** warnings → **{tier['action']}**.")

    # ---------- case commands ----------

    def _case_embed(self, guild: discord.Guild, c, proofs=()):
        embed = discord.Embed(title=f"Case #{c['case_no']} — {CASE_ACTIONS.get(c['action'], c['action'].title())}", color=COLOR)
        embed.add_field(name="User", value=f"<@{c['user_id']}> (`{c['user_id']}`)")
        embed.add_field(name="Moderator", value=f"<@{c['moderator_id']}>")
        embed.add_field(name="When", value=f"<t:{c['created_at']}:R>")
        embed.add_field(name="Reason", value=(c["reason"] or "No reason provided")[:1000], inline=False)
        if proofs:
            embed.add_field(name="Proof", value="\n".join(f"{i}. {p['url']}" for i, p in enumerate(proofs, 1))[:1000], inline=False)
        return embed

    @commands.group(name="case", invoke_without_command=True)
    @fake_or_real_permission("moderate_members")
    async def case(self, ctx: commands.Context, number: Optional[int] = None):
        """View a case by number (or the latest)."""
        await ctx.invoke(self.case_view, number=number)

    @case.command(name="view", aliases=["show"])
    async def case_view(self, ctx: commands.Context, number: Optional[int] = None):
        c = await db.case_get(ctx.guild.id, number) if number else await db.case_last(ctx.guild.id)
        if not c:
            return await ctx.send("Case not found.")
        await ctx.send(embed=self._case_embed(ctx.guild, c, await db.proof_list(ctx.guild.id, c["case_no"])))

    @case.command(name="last")
    async def case_last(self, ctx: commands.Context):
        await ctx.invoke(self.case_view, number=None)

    @case.command(name="add", aliases=["create"])
    async def case_add(self, ctx: commands.Context, user: discord.User, action: str, *, reason: str = "No reason provided"):
        """Manually record a case: case add @user <action> [reason]"""
        n = await db.case_add(ctx.guild.id, user.id, ctx.author.id, action.lower()[:20], reason)
        await style.ok(ctx, f"Created case **#{n}**.")

    @case.command(name="edit")
    async def case_edit(self, ctx: commands.Context, number: int, *, reason: str):
        if not await db.case_get(ctx.guild.id, number):
            return await ctx.send("Case not found.")
        await db.case_update_reason(ctx.guild.id, number, reason)
        await style.ok(ctx, f"Updated case **#{number}**.")

    @case.command(name="remove", aliases=["delete"])
    @commands.has_permissions(manage_guild=True)
    async def case_remove(self, ctx: commands.Context, number: int):
        if not await db.case_get(ctx.guild.id, number):
            return await ctx.send("Case not found.")
        await db.case_remove(ctx.guild.id, number)
        await style.ok(ctx, f"Removed case **#{number}**.")

    @case.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def case_reset(self, ctx: commands.Context):
        await db.case_reset(ctx.guild.id)
        await style.ok(ctx, "All cases deleted.")

    @commands.command(name="cases")
    @fake_or_real_permission("moderate_members")
    async def cases(self, ctx: commands.Context, user: Optional[discord.User] = None):
        """List cases for a user."""
        user = user or ctx.author
        rows = await db.cases_for_user(ctx.guild.id, user.id, 15)
        if not rows:
            return await ctx.send(f"No cases for **{user}**.")
        lines = [f"`#{r['case_no']}` **{r['action']}** — {(r['reason'] or '')[:60]} (<t:{r['created_at']}:R>)" for r in rows]
        await ctx.send(embed=discord.Embed(title=f"Cases for {user}", description="\n".join(lines), color=COLOR))

    @commands.command(name="modhistory", aliases=["modcases"])
    @fake_or_real_permission("moderate_members")
    async def modhistory(self, ctx: commands.Context, moderator: Optional[discord.User] = None):
        """Cases handed out by a moderator."""
        moderator = moderator or ctx.author
        rows = await db.cases_by_mod(ctx.guild.id, moderator.id, 15)
        if not rows:
            return await ctx.send(f"No cases by **{moderator}**.")
        lines = [f"`#{r['case_no']}` **{r['action']}** → <@{r['user_id']}> (<t:{r['created_at']}:R>)" for r in rows]
        await ctx.send(embed=discord.Embed(title=f"Cases by {moderator}", description="\n".join(lines), color=COLOR))

    @commands.command(name="reason")
    @fake_or_real_permission("moderate_members")
    async def reason(self, ctx: commands.Context, case: str, *, text: str):
        """Set a case's reason: reason <number|last> <text>"""
        if case.lower() == "last":
            c = await db.case_last(ctx.guild.id)
        elif case.isdigit():
            c = await db.case_get(ctx.guild.id, int(case))
        else:
            c = None
        if not c:
            return await ctx.send("Case not found.")
        await db.case_update_reason(ctx.guild.id, c["case_no"], text)
        await style.ok(ctx, f"Updated reason for case **#{c['case_no']}**.")

    # ---------- proof ----------

    @commands.group(name="proof", invoke_without_command=True)
    @fake_or_real_permission("moderate_members")
    async def proof(self, ctx: commands.Context):
        """Attach evidence to cases: proof add|list|remove."""
        await ctx.send("Use `proof add <case> [url]` (or attach an image), `proof list <case>`, `proof remove <case> <#>`.")

    @proof.command(name="add")
    async def proof_add(self, ctx: commands.Context, case: int, url: Optional[str] = None):
        if not await db.case_get(ctx.guild.id, case):
            return await ctx.send("Case not found.")
        urls = [url] if url else [a.url for a in ctx.message.attachments]
        if not urls:
            return await ctx.send("Give a URL or attach a file.")
        for u in urls:
            await db.proof_add(ctx.guild.id, case, u)
        await style.ok(ctx, f"Added {len(urls)} proof item(s) to case **#{case}**.")

    @proof.command(name="list")
    async def proof_list(self, ctx: commands.Context, case: int):
        rows = await db.proof_list(ctx.guild.id, case)
        if not rows:
            return await ctx.send("No proof on that case.")
        await ctx.send("\n".join(f"{i}. {r['url']}" for i, r in enumerate(rows, 1))[:1900])

    @proof.command(name="remove", aliases=["delete"])
    async def proof_remove(self, ctx: commands.Context, case: int, index: int):
        ok = await db.proof_remove(ctx.guild.id, case, index)
        await style.ok(ctx, "Removed.") if ok else await ctx.send("No such proof item.")

    # ---------- warn escalation ----------

    @commands.group(name="warnpunish", aliases=["wpunish"], invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def warnpunish(self, ctx: commands.Context):
        """Automatic punishments at warning counts."""
        await ctx.invoke(self.warnpunish_list)

    @warnpunish.command(name="add")
    async def warnpunish_add(self, ctx: commands.Context, count: int, action: str, minutes: int = 10):
        """warnpunish add <warn count> <timeout|kick|ban> [minutes for timeout]"""
        if action.lower() not in PUNISH_ACTIONS:
            return await ctx.send(f"Action must be one of: {', '.join(PUNISH_ACTIONS)}.")
        if not 1 <= count <= 50:
            return await ctx.send("Warn count must be 1–50.")
        await db.warn_punish_set(ctx.guild.id, count, action.lower(), max(1, min(minutes, 40320)))
        await ctx.send(f"At **{count}** warnings → **{action.lower()}**" + (f" ({minutes}m)" if action.lower() == "timeout" else "") + ".")

    @warnpunish.command(name="remove", aliases=["delete"])
    async def warnpunish_remove(self, ctx: commands.Context, count: int):
        await db.warn_punish_remove(ctx.guild.id, count)
        await ctx.send(f"Removed the tier at {count} warnings.")

    @warnpunish.command(name="list")
    async def warnpunish_list(self, ctx: commands.Context):
        rows = await db.warn_punish_list(ctx.guild.id)
        if not rows:
            return await ctx.send("No warn punishments set. Use `warnpunish add <count> <action>`.")
        await ctx.send("\n".join(
            f"**{r['count']}** warnings → {r['action']}" + (f" ({r['minutes']}m)" if r["action"] == "timeout" else "")
            for r in rows
        ))

    # ---------- silent mute ----------

    @commands.command(name="smute", aliases=["silentmute"])
    @fake_or_real_permission("moderate_members")
    @commands.bot_has_permissions(moderate_members=True)
    async def smute(self, ctx: commands.Context, member: discord.Member, duration: str = "10m", *, reason: str = "No reason provided"):
        """Timeout someone silently (your command message is deleted, no reply)."""
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
        ok, _ = hierarchy_ok(ctx, member)
        if not ok:
            return
        try:
            delta = parse_duration(duration)
        except ValueError:
            delta = datetime.timedelta(minutes=10)
            reason = f"{duration} {reason}".strip()
        delta = min(delta, datetime.timedelta(days=28))
        try:
            await member.timeout(delta, reason=f"{ctx.author}: {reason} (silent)")
            await db.case_add(ctx.guild.id, member.id, ctx.author.id, "timeout", f"{reason} (silent)")
        except discord.HTTPException:
            pass

    @commands.command(name="sunmute", aliases=["silentunmute"])
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def sunmute(self, ctx: commands.Context, member: discord.Member):
        """Remove a timeout silently."""
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
        try:
            await member.timeout(None, reason=f"{ctx.author}: silent unmute")
        except discord.HTTPException:
            pass

    # ---------- ban recent ----------

    @commands.command(name="banrecent", aliases=["bantime"])
    @fake_or_real_permission("ban_members")
    @commands.bot_has_permissions(ban_members=True)
    async def banrecent(self, ctx: commands.Context, minutes: int = 10):
        """Pick recent joiners (last N minutes) to ban from a menu."""
        cutoff = discord.utils.utcnow() - datetime.timedelta(minutes=max(1, min(minutes, 1440)))
        members = [m for m in ctx.guild.members if m.joined_at and m.joined_at >= cutoff and not m.bot and hierarchy_ok(ctx, m)[0]]
        members.sort(key=lambda m: m.joined_at, reverse=True)
        if not members:
            return await ctx.send(f"Nobody joined in the last {minutes} minutes.")
        await ctx.send(
            f"**{len(members)}** member(s) joined in the last {minutes}m (showing up to 25):",
            view=BanRecentView(ctx.author.id, members),
        )

    # ---------- role restore ----------

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        try:
            ids = [r.id for r in member.roles if not r.is_default() and not r.managed]
            if ids:
                await db.role_backup_save(member.guild.id, member.id, json.dumps(ids))
        except Exception:
            pass

    @commands.command(name="rolerestore", aliases=["rrestore"])
    @fake_or_real_permission("manage_roles")
    @commands.bot_has_permissions(manage_roles=True)
    async def rolerestore(self, ctx: commands.Context, member: discord.Member):
        """Give a returning member back the roles they had when they left."""
        raw = await db.role_backup_get(ctx.guild.id, member.id)
        if not raw:
            return await ctx.send("No saved roles for that member.")
        roles = [ctx.guild.get_role(i) for i in json.loads(raw)]
        roles = [r for r in roles if r and r < ctx.guild.me.top_role and r not in member.roles
                 and (ctx.author.id == ctx.guild.owner_id or r < ctx.author.top_role)]
        if not roles:
            return await ctx.send("Nothing restorable (roles deleted or above you/me).")
        try:
            await member.add_roles(*roles, reason=f"{ctx.author}: role restore")
        except discord.HTTPException as e:
            return await style.err(ctx, f"Discord refused: {e}")
        await style.ok(ctx, f"Restored {len(roles)} role(s) to **{member.display_name}**.")

    # ---------- stickers ----------

    @commands.group(name="sticker", invoke_without_command=True)
    async def sticker(self, ctx: commands.Context):
        """Manage server stickers: add / remove / list."""
        await ctx.send("Use `sticker add <name> [image url]` (or attach a PNG), `sticker remove <name>`, `sticker list`.")

    @sticker.command(name="add")
    @commands.has_permissions(manage_expressions=True)
    @commands.bot_has_permissions(manage_expressions=True)
    async def sticker_add(self, ctx: commands.Context, name: str, url: Optional[str] = None):
        url = url or (ctx.message.attachments[0].url if ctx.message.attachments else None)
        if ctx.message.stickers and not url:
            url = ctx.message.stickers[0].url
        if not url:
            return await ctx.send("Give an image URL, attach a PNG/APNG, or send a sticker.")
        data = await self._download(url)
        if data is None:
            return await ctx.send("Couldn't download that image.")
        if len(data) > 512 * 1024:
            return await ctx.send("Stickers must be under 512 KB.")
        import io
        try:
            created = await ctx.guild.create_sticker(
                name=name[:30], description=f"Added by {ctx.author}"[:100], emoji="🙂",
                file=discord.File(io.BytesIO(data), filename="sticker.png"), reason=f"{ctx.author}: sticker add",
            )
        except discord.HTTPException as e:
            return await style.err(ctx, f"Discord refused: {e}")
        await style.ok(ctx, f"Added sticker **{created.name}**.")

    @sticker.command(name="remove", aliases=["delete"])
    @commands.has_permissions(manage_expressions=True)
    @commands.bot_has_permissions(manage_expressions=True)
    async def sticker_remove(self, ctx: commands.Context, *, name: str):
        st = discord.utils.find(lambda s: s.name.lower() == name.lower(), ctx.guild.stickers)
        if not st:
            return await ctx.send("No sticker with that name.")
        await st.delete(reason=f"{ctx.author}: sticker remove")
        await style.ok(ctx, f"Deleted sticker **{st.name}**.")

    @sticker.command(name="list")
    async def sticker_list(self, ctx: commands.Context):
        if not ctx.guild.stickers:
            return await ctx.send("No stickers.")
        await ctx.send(", ".join(f"`{s.name}`" for s in ctx.guild.stickers)[:1900])

    async def _download(self, url: str) -> Optional[bytes]:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
                async with s.get(url) as r:
                    return await r.read() if r.status == 200 else None
        except aiohttp.ClientError:
            return None

    # ---------- emoji extras ----------

    @commands.Cog.listener()
    async def on_ready(self):
        # Attach extra subcommands to the existing `emoji` group (prefix only).
        grp = self.bot.get_command("emoji")
        if isinstance(grp, commands.Group):
            for cmd, sub_name in ((self.emoji_addmany, "addmany"), (self.emoji_cleanduplicates, "cleanduplicates")):
                if grp.get_command(sub_name) is None:
                    try:
                        sub = commands.Command(cmd.callback, name=sub_name, help=cmd.help)
                        sub.cog = self
                        grp.add_command(sub)
                    except Exception:
                        pass

    @commands.command(name="emojiaddmany", aliases=["emojis_add"], hidden=True)
    @commands.has_permissions(manage_expressions=True)
    @commands.bot_has_permissions(manage_expressions=True)
    async def emoji_addmany(self, ctx: commands.Context, *, emojis: str):
        """Copy several custom emoji at once: emoji addmany <:a:1> <:b:2> ..."""
        found = CUSTOM_EMOJI_RE.findall(emojis)[:20]
        if not found:
            return await ctx.send("Paste some custom emoji.")
        added = 0
        for animated, name, eid in found:
            data = await self._download(f"https://cdn.discordapp.com/emojis/{eid}.{'gif' if animated else 'png'}")
            if not data or len(data) > 256 * 1024:
                continue
            try:
                await ctx.guild.create_custom_emoji(name=name, image=data, reason=f"{ctx.author}: emoji addmany")
                added += 1
            except discord.HTTPException:
                break
        await style.ok(ctx, f"Added **{added}/{len(found)}** emoji.")

    @commands.command(name="emojicleanduplicates", hidden=True)
    @commands.has_permissions(manage_expressions=True)
    @commands.bot_has_permissions(manage_expressions=True)
    async def emoji_cleanduplicates(self, ctx: commands.Context):
        """Delete emoji whose image is identical to another (keeps the oldest)."""
        seen: dict[str, discord.Emoji] = {}
        removed = 0
        async with ctx.typing():
            for e in sorted(ctx.guild.emojis, key=lambda e: e.id)[:150]:
                try:
                    h = hashlib.sha1(await e.read()).hexdigest()
                except discord.HTTPException:
                    continue
                if h in seen:
                    try:
                        await e.delete(reason=f"{ctx.author}: duplicate of {seen[h].name}")
                        removed += 1
                    except discord.HTTPException:
                        pass
                else:
                    seen[h] = e
        await style.ok(ctx, f"Removed **{removed}** duplicate emoji.")

    # ---------- extra purge filters ----------

    async def _purge_where(self, ctx: commands.Context, amount: int, check, **kwargs):
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
        deleted = await ctx.channel.purge(limit=amount, check=check, **kwargs)
        await ctx.send(f"🧹 Deleted {len(deleted)} message(s).", delete_after=4)

    @commands.command(name="purgestartswith", aliases=["pstart"])
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgestartswith(self, ctx, text: str, amount: commands.Range[int, 1, 500] = 50):
        """Delete messages starting with text."""
        await self._purge_where(ctx, amount, lambda m: m.content.lower().startswith(text.lower()), before=ctx.message)

    @commands.command(name="purgeendswith", aliases=["pend"])
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgeendswith(self, ctx, text: str, amount: commands.Range[int, 1, 500] = 50):
        """Delete messages ending with text."""
        await self._purge_where(ctx, amount, lambda m: m.content.lower().endswith(text.lower()), before=ctx.message)

    @commands.command(name="purgeafter")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgeafter(self, ctx, message_id: int):
        """Delete every message after the given message ID."""
        await self._purge_where(ctx, 1000, None, after=discord.Object(id=message_id), before=ctx.message)

    @commands.command(name="purgebefore")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgebefore(self, ctx, message_id: int, amount: commands.Range[int, 1, 500] = 50):
        """Delete N messages before the given message ID."""
        await self._purge_where(ctx, amount, None, before=discord.Object(id=message_id))

    @commands.command(name="purgerole")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgerole(self, ctx, role: discord.Role, amount: commands.Range[int, 1, 500] = 50):
        """Delete recent messages from members with a role."""
        await self._purge_where(
            ctx, amount, lambda m: isinstance(m.author, discord.Member) and role in m.author.roles, before=ctx.message
        )

    @commands.command(name="purgementions")
    @fake_or_real_permission("manage_messages")
    @commands.bot_has_permissions(manage_messages=True)
    async def purgementions(self, ctx, amount: commands.Range[int, 1, 500] = 50):
        """Delete recent messages that mention users, roles or everyone."""
        await self._purge_where(
            ctx, amount, lambda m: bool(m.mentions or m.role_mentions or m.mention_everyone), before=ctx.message
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ModerationCases(bot))
