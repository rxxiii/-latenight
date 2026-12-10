import asyncio
import io
import time
import uuid

import discord
from discord import app_commands
from discord.ext import commands

from database import db
from cogs import style


class Tickets(commands.Cog):
    """Ticket panels: members click a button to open a private support channel."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.hybrid_command(name="ticketpanel", description="Post a panel members can click to open a ticket.")
    @commands.has_permissions(manage_channels=True)
    @app_commands.describe(
        category="Category tickets will be created under",
        support_role="Role that can see and manage tickets",
        title="Panel embed title",
        description="Panel embed description",
        channel="Channel to post the panel in (defaults to here)",
    )
    async def ticketpanel(self, ctx: commands.Context, category: discord.CategoryChannel,
                           support_role: discord.Role, title: str = "Support",
                           description: str = "Click the button below to open a ticket.",
                           channel: discord.TextChannel = None):
        channel = channel or ctx.channel
        custom_id = f"ticketopen_{uuid.uuid4().hex[:16]}"

        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="Open Ticket", custom_id=custom_id, style=discord.ButtonStyle.success, emoji="🎫"))

        embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
        message = await channel.send(embed=embed, view=view)

        await db.add_ticket_panel(
            ctx.guild.id, channel.id, message.id, category.id, support_role.id,
            title, description, "Open Ticket", custom_id,
        )
        await ctx.send(f"Ticket panel posted in {channel.mention}.")

    @commands.hybrid_command(name="ticketclose", description="Close the current ticket.")
    async def ticketclose(self, ctx: commands.Context):
        ticket = await db.get_ticket(ctx.channel.id)
        if ticket is None or ticket["status"] != "open":
            return await ctx.send("This isn't an open ticket channel.")
        await ctx.send("🔒 Closing this ticket in 5 seconds...")
        await self._send_transcript(ctx.channel, ticket)
        await db.ticket_update(ctx.channel.id, status="closed", closed_at=int(time.time()))
        await asyncio.sleep(5)
        await ctx.channel.delete(reason=f"Ticket closed by {ctx.author}")

    @commands.hybrid_command(name="ticketadd", description="Add a member to the current ticket.")
    @app_commands.describe(member="Member to add to this ticket")
    async def ticketadd(self, ctx: commands.Context, member: discord.Member):
        ticket = await db.get_ticket(ctx.channel.id)
        if ticket is None:
            return await ctx.send("This isn't a ticket channel.")
        await ctx.channel.set_permissions(member, view_channel=True, send_messages=True, read_message_history=True)
        await ctx.send(f"Added {member.mention} to the ticket.")

    @commands.hybrid_command(name="ticketremove", description="Remove a member from the current ticket.")
    @app_commands.describe(member="Member to remove from this ticket")
    async def ticketremove(self, ctx: commands.Context, member: discord.Member):
        ticket = await db.get_ticket(ctx.channel.id)
        if ticket is None:
            return await ctx.send("This isn't a ticket channel.")
        await ctx.channel.set_permissions(member, overwrite=None)
        await ctx.send(f"Removed {member.mention} from the ticket.")

    # ---------- extended ticket tools (prefix commands: ticket <sub>) ----------

    async def _transcript_file(self, channel: discord.TextChannel) -> discord.File:
        lines = []
        async for m in channel.history(limit=None, oldest_first=True):
            ts = m.created_at.strftime("%Y-%m-%d %H:%M:%S")
            body = m.content or ""
            if m.attachments:
                body += " " + " ".join(a.url for a in m.attachments)
            if m.embeds and not body:
                body = "[embed]"
            lines.append(f"[{ts}] {m.author} ({m.author.id}): {body}")
        data = "\n".join(lines) or "(empty)"
        return discord.File(io.BytesIO(data.encode("utf-8")), filename=f"transcript-{channel.name}.txt")

    async def _send_transcript(self, channel: discord.TextChannel, ticket) -> None:
        """Post the transcript in the channel and DM it to the ticket owner."""
        try:
            await channel.send("📄 Transcript:", file=await self._transcript_file(channel))
        except discord.HTTPException:
            pass
        owner = channel.guild.get_member(ticket["owner_id"])
        if owner:
            try:
                await owner.send(f"Transcript of your ticket in **{channel.guild.name}**:", file=await self._transcript_file(channel))
            except discord.HTTPException:
                pass

    async def _staff_check(self, ctx: commands.Context, ticket) -> bool:
        p = ctx.author.guild_permissions
        if p.administrator or p.manage_channels:
            return True
        role_ids = set(await db.ticket_staff_list(ctx.guild.id))
        if ticket and ticket["panel_id"]:
            cur = await db.conn.execute("SELECT support_role_id FROM ticket_panels WHERE id = ?", (ticket["panel_id"],))
            row = await cur.fetchone()
            if row and row["support_role_id"]:
                role_ids.add(row["support_role_id"])
        return any(r.id in role_ids for r in ctx.author.roles)

    async def _ticket_ctx(self, ctx: commands.Context, need_staff=True, status=None):
        ticket = await db.get_ticket(ctx.channel.id)
        if ticket is None:
            await ctx.send("This isn't a ticket channel.")
            return None
        if status and ticket["status"] != status:
            await ctx.send(f"This ticket is {ticket['status']}.")
            return None
        if need_staff and not await self._staff_check(ctx, ticket):
            await ctx.send("Only ticket staff can do that.")
            return None
        return ticket

    @commands.group(name="ticket", invoke_without_command=True)
    async def ticket(self, ctx: commands.Context):
        """Ticket tools: claim, unclaim, close, reopen, delete, rename, allow, deny, list, stats, staff, blacklist."""
        await ctx.send(
            "`ticket claim|unclaim|close|reopen|delete|rename|topic|allow|deny|transfer|list|stats|staff|blacklist`"
        )

    @ticket.command(name="claim")
    async def ticket_claim(self, ctx: commands.Context):
        t = await self._ticket_ctx(ctx, status="open")
        if not t:
            return
        if t["claimed_by"]:
            return await ctx.send(f"Already claimed by <@{t['claimed_by']}>.", allowed_mentions=discord.AllowedMentions.none())
        await db.ticket_update(ctx.channel.id, claimed_by=ctx.author.id)
        await ctx.send(f"🙋 {ctx.author.mention} claimed this ticket.")

    @ticket.command(name="unclaim")
    async def ticket_unclaim(self, ctx: commands.Context):
        t = await self._ticket_ctx(ctx, status="open")
        if not t:
            return
        if not t["claimed_by"]:
            return await ctx.send("Nobody has claimed this ticket.")
        await db.ticket_update(ctx.channel.id, claimed_by=None)
        await ctx.send("Ticket unclaimed.")

    @ticket.command(name="transfer")
    async def ticket_transfer(self, ctx: commands.Context, member: discord.Member):
        t = await self._ticket_ctx(ctx, status="open")
        if not t:
            return
        await db.ticket_update(ctx.channel.id, claimed_by=member.id)
        await ctx.send(f"Ticket transferred to {member.mention}.")

    @ticket.command(name="close")
    async def ticket_close(self, ctx: commands.Context, *, reason: str = "No reason provided"):
        """Close (archive) the ticket with a transcript; it can be reopened."""
        t = await self._ticket_ctx(ctx, need_staff=False, status="open")
        if not t:
            return
        if ctx.author.id != t["owner_id"] and not await self._staff_check(ctx, t):
            return await ctx.send("Only the ticket owner or staff can close this.")
        await self._send_transcript(ctx.channel, t)
        owner = ctx.guild.get_member(t["owner_id"])
        if owner:
            try:
                await ctx.channel.set_permissions(owner, send_messages=False, view_channel=True)
            except discord.HTTPException:
                pass
        await db.ticket_update(ctx.channel.id, status="closed", closed_at=int(time.time()))
        try:
            await ctx.channel.edit(name=f"closed-{ctx.channel.name}"[:100], reason=f"Ticket closed: {reason}")
        except discord.HTTPException:
            pass
        await ctx.send(f"🔒 Ticket closed — {reason}. Staff can `ticket reopen` or `ticket delete`.")

    @ticket.command(name="reopen")
    async def ticket_reopen(self, ctx: commands.Context):
        t = await self._ticket_ctx(ctx, status="closed")
        if not t:
            return
        owner = ctx.guild.get_member(t["owner_id"])
        if owner:
            try:
                await ctx.channel.set_permissions(owner, view_channel=True, send_messages=True, read_message_history=True)
            except discord.HTTPException:
                pass
        await db.ticket_update(ctx.channel.id, status="open", closed_at=None)
        try:
            await ctx.channel.edit(name=ctx.channel.name.removeprefix("closed-"))
        except discord.HTTPException:
            pass
        await ctx.send("🔓 Ticket reopened.")

    @ticket.command(name="delete")
    async def ticket_delete(self, ctx: commands.Context):
        t = await self._ticket_ctx(ctx)
        if not t:
            return
        await ctx.send("🗑️ Deleting this ticket in 5 seconds…")
        await db.ticket_update(ctx.channel.id, status="closed", closed_at=int(time.time()))
        await asyncio.sleep(5)
        await ctx.channel.delete(reason=f"Ticket deleted by {ctx.author}")

    @ticket.command(name="rename")
    async def ticket_rename(self, ctx: commands.Context, *, name: str):
        if not await self._ticket_ctx(ctx):
            return
        await ctx.channel.edit(name=name[:100], reason=f"{ctx.author}: ticket rename")
        await style.ok(ctx, f"Renamed to **{name[:100]}**.")

    @ticket.command(name="topic")
    async def ticket_topic(self, ctx: commands.Context, *, text: str):
        if not await self._ticket_ctx(ctx):
            return
        await db.ticket_update(ctx.channel.id, topic=text[:200])
        try:
            await ctx.channel.edit(topic=text[:1000])
        except discord.HTTPException:
            pass
        await style.ok(ctx, "Topic set.")

    @ticket.command(name="allow")
    async def ticket_allow(self, ctx: commands.Context, target: discord.Member | discord.Role):
        if not await self._ticket_ctx(ctx):
            return
        await ctx.channel.set_permissions(target, view_channel=True, send_messages=True, read_message_history=True)
        await style.ok(ctx, f"{target.mention} can now access this ticket.", allowed_mentions=discord.AllowedMentions.none())

    @ticket.command(name="deny")
    async def ticket_deny(self, ctx: commands.Context, target: discord.Member | discord.Role):
        if not await self._ticket_ctx(ctx):
            return
        await ctx.channel.set_permissions(target, overwrite=None)
        await style.ok(ctx, f"Removed {target.mention} from this ticket.", allowed_mentions=discord.AllowedMentions.none())

    @ticket.command(name="list")
    @commands.has_permissions(manage_channels=True)
    async def ticket_list(self, ctx: commands.Context, status: str = "open"):
        rows = await db.ticket_list(ctx.guild.id, status.lower())
        if not rows:
            return await ctx.send(f"No {status} tickets.")
        lines = []
        for r in rows[:25]:
            claimed = f" • claimed by <@{r['claimed_by']}>" if r["claimed_by"] else ""
            lines.append(f"<#{r['channel_id']}> — <@{r['owner_id']}>{claimed}")
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @ticket.command(name="stats")
    @commands.has_permissions(manage_channels=True)
    async def ticket_stats(self, ctx: commands.Context):
        stats = await db.ticket_stats(ctx.guild.id)
        total = sum(stats.values())
        await ctx.send(f"🎫 **{total}** tickets total — open: **{stats.get('open', 0)}**, closed: **{stats.get('closed', 0)}**.")

    @ticket.group(name="staff", invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def ticket_staff(self, ctx: commands.Context):
        """Extra roles that can see every new ticket."""
        ids = await db.ticket_staff_list(ctx.guild.id)
        await ctx.send("Extra staff roles: " + (", ".join(f"<@&{i}>" for i in ids) if ids else "none"),
                       allowed_mentions=discord.AllowedMentions.none())

    @ticket_staff.command(name="add")
    async def ticket_staff_add(self, ctx: commands.Context, role: discord.Role):
        await db.ticket_staff_add(ctx.guild.id, role.id)
        await ctx.send(f"{role.mention} added to ticket staff (applies to new tickets).", allowed_mentions=discord.AllowedMentions.none())

    @ticket_staff.command(name="remove")
    async def ticket_staff_remove(self, ctx: commands.Context, role: discord.Role):
        await db.ticket_staff_remove(ctx.guild.id, role.id)
        await ctx.send(f"{role.mention} removed from ticket staff.", allowed_mentions=discord.AllowedMentions.none())

    @ticket.group(name="blacklist", aliases=["bl"], invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def ticket_blacklist(self, ctx: commands.Context):
        """Members blocked from opening tickets."""
        ids = await db.ticket_bl_list(ctx.guild.id)
        await ctx.send("Blocked: " + (", ".join(f"<@{i}>" for i in ids) if ids else "nobody"),
                       allowed_mentions=discord.AllowedMentions.none())

    @ticket_blacklist.command(name="add")
    async def ticket_bl_add(self, ctx: commands.Context, member: discord.Member):
        await db.ticket_bl_add(ctx.guild.id, member.id)
        await ctx.send(f"🚫 {member.mention} can no longer open tickets.", allowed_mentions=discord.AllowedMentions.none())

    @ticket_blacklist.command(name="remove")
    async def ticket_bl_remove(self, ctx: commands.Context, member: discord.Member):
        await db.ticket_bl_remove(ctx.guild.id, member.id)
        await style.ok(ctx, f"{member.mention} can open tickets again.", allowed_mentions=discord.AllowedMentions.none())


    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = interaction.data.get("custom_id", "")
        if not custom_id.startswith("ticketopen_"):
            return

        panel = await db.get_ticket_panel(custom_id)
        if panel is None:
            return await interaction.response.send_message("This panel is no longer configured.", ephemeral=True)

        guild = interaction.guild
        if interaction.user.id in await db.ticket_bl_list(guild.id):
            return await interaction.response.send_message("You are blocked from opening tickets.", ephemeral=True)
        existing = await db.get_open_ticket_for_user(guild.id, interaction.user.id, panel["id"])
        if existing:
            existing_channel = guild.get_channel(existing["channel_id"])
            if existing_channel:
                return await interaction.response.send_message(
                    f"You already have an open ticket: {existing_channel.mention}", ephemeral=True
                )

        await interaction.response.send_message("Opening your ticket...", ephemeral=True)

        category = guild.get_channel(panel["category_id"])
        support_role = guild.get_role(panel["support_role_id"])

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        if support_role:
            overwrites[support_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        for rid in await db.ticket_staff_list(guild.id):
            extra = guild.get_role(rid)
            if extra:
                overwrites[extra] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        channel_name = f"ticket-{interaction.user.name}"[:100]
        ticket_channel = await guild.create_text_channel(
            channel_name, category=category, overwrites=overwrites,
            reason=f"Ticket opened by {interaction.user}",
        )
        await db.create_ticket(guild.id, ticket_channel.id, interaction.user.id, panel["id"])

        embed = discord.Embed(
            title="New Ticket",
            description=f"{interaction.user.mention} welcome! {support_role.mention if support_role else ''} will be with you shortly.\n\n"
                        f"Use `/ticketclose` when this is resolved.",
            color=discord.Color.green(),
        )
        await ticket_channel.send(
            content=f"{interaction.user.mention} {support_role.mention if support_role else ''}",
            embed=embed,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Tickets(bot))
