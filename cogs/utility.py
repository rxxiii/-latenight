import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from database import db
from cogs.moderation import hierarchy_ok

CUSTOM_EMOJI_RE = re.compile(r"<(a?):(\w+):(\d+)>")



def _no_role_pings():
    return discord.AllowedMentions.none()


async def _bleed_role_embed(ctx: commands.Context, text: str):
    embed = discord.Embed(description=text, color=discord.Color.blurple())
    await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


async def find_role(guild: discord.Guild, query: str) -> discord.Role | None:
    """Resolve a role from a mention/ID/exact name first, then fall back to
    startswith/contains matching so ',role @user pic' can still find a role
    named 'pics'."""
    query = query.strip()
    if query.startswith("<@&") and query.endswith(">"):
        try:
            return guild.get_role(int(query[3:-1]))
        except ValueError:
            pass
    if query.isdigit():
        role = guild.get_role(int(query))
        if role:
            return role

    query_lower = query.lower()
    for role in guild.roles:
        if role.name.lower() == query_lower:
            return role
    for role in guild.roles:
        if role.name.lower().startswith(query_lower):
            return role
    for role in guild.roles:
        if query_lower in role.name.lower():
            return role
    return None


class Utility(commands.Cog):
    """AFK status, avatar/banner lookup, and role management."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ---------- afk ----------

    @commands.hybrid_command(name="afk", description="Set yourself as AFK. Anyone who @mentions you will be told.")
    @app_commands.describe(reason="Optional reason")
    async def afk(self, ctx: commands.Context, *, reason: str = "AFK"):
        await db.set_afk(ctx.guild.id, ctx.author.id, reason, int(time.time()))
        embed = discord.Embed(
            description=f"✅ {ctx.author.mention}: You're now AFK with the status: **{reason}**",
            color=discord.Color.green(),
        )
        await ctx.send(embed=embed, allowed_mentions=_no_role_pings())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return

        # Coming back from AFK
        existing = await db.get_afk(message.guild.id, message.author.id)
        if existing:
            await db.remove_afk(message.guild.id, message.author.id)
            try:
                embed = discord.Embed(
                    description=f"✅ Welcome back {message.author.mention}, I've removed your AFK.",
                    color=discord.Color.green(),
                )
                await message.channel.send(embed=embed, delete_after=8)
            except discord.HTTPException:
                pass

        # Mentioning someone who's AFK
        for mentioned in message.mentions:
            if mentioned.bot:
                continue
            afk_row = await db.get_afk(message.guild.id, mentioned.id)
            if afk_row:
                try:
                    embed = discord.Embed(
                        description=f"💤 {mentioned.mention} is AFK: **{afk_row['reason']}**",
                        color=discord.Color.greyple(),
                    )
                    await message.channel.send(embed=embed, delete_after=8)
                except discord.HTTPException:
                    pass

    # ---------- avatar / banner ----------

    @commands.hybrid_command(name="avatar", aliases=["av"], description="Show a member's global (account) avatar.")
    @app_commands.describe(member="Member to look up (defaults to you)")
    async def avatar(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        user = await self.bot.fetch_user(member.id)  # a clean User object always has the global avatar, never a per-server override
        embed = discord.Embed(title=f"{member}'s avatar", color=discord.Color.blurple())
        embed.set_image(url=user.display_avatar.url)
        await ctx.send(embed=embed, allowed_mentions=_no_role_pings())

    @commands.command(name="sav", description="Show a member's server-specific avatar, if they have one.")
    async def server_avatar(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        if member.guild_avatar is None:
            return await ctx.send(f"**{member}** doesn't have a server-specific avatar set here.", allowed_mentions=_no_role_pings())
        embed = discord.Embed(title=f"{member}'s server avatar", color=discord.Color.blurple())
        embed.set_image(url=member.guild_avatar.url)
        await ctx.send(embed=embed, allowed_mentions=_no_role_pings())

    @commands.command(name="botperms", description="Diagnostic: show what the bot's cache thinks its roles/permissions are.")
    async def botperms(self, ctx: commands.Context):
        # For debugging the "bot has Administrator in Discord's UI but a
        # permission check still fails" case — shows the bot's actual
        # cached role list and whether discord.py's own permission
        # resolution currently sees administrator, straight from the live
        # gateway cache rather than guessing.
        me = ctx.guild.me
        roles = [f"{r.name} (id={r.id}, perms_value={r.permissions.value})" for r in me.roles if not r.is_default()]
        guild_admin = me.guild_permissions.administrator
        channel_perms = ctx.channel.permissions_for(me)
        # Locally, Permissions(role_value).administrator == True ALWAYS implies
        # .move_members == True too (administrator short-circuits to
        # Permissions.all() before any overwrite is even considered) — so if
        # production disagrees, the discord.py build actually running here is
        # the thing to check first, not the Discord-side role config.
        lines = [
            f"discord.py version (this running process): {discord.__version__}",
            f"Bot's roles: {', '.join(roles) if roles else '(none besides @everyone)'}",
            f"guild_permissions.administrator: {guild_admin}",
            f"guild_permissions.move_members: {me.guild_permissions.move_members}",
            f"This channel's permissions_for(bot).administrator: {channel_perms.administrator}",
            f"This channel's permissions_for(bot).move_members: {channel_perms.move_members}",
            f"Permissions.all().move_members (sanity check, should be True): {discord.Permissions.all().move_members}",
            f"Top role position: {me.top_role.name} (position {me.top_role.position})",
            f"Channel type: {type(ctx.channel).__name__}",
        ]
        await ctx.send("```\n" + "\n".join(lines) + "\n```")

    @commands.command(name="banner", description="Show a member's profile banner.")
    async def banner(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        user = await self.bot.fetch_user(member.id)  # banner isn't populated on cached Member objects
        if user.banner is None:
            return await ctx.send(f"**{member}** doesn't have a banner set.", allowed_mentions=_no_role_pings())
        embed = discord.Embed(title=f"{member}'s banner", color=discord.Color.blurple())
        embed.set_image(url=user.banner.url)
        await ctx.send(embed=embed, allowed_mentions=_no_role_pings())

    @commands.command(name="sbanner", description="Show a member's server-specific banner, if they have one.")
    async def server_banner(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        guild_banner = getattr(member, "guild_banner", None)
        if guild_banner is None:
            return await ctx.send(f"**{member}** doesn't have a server-specific banner set here.", allowed_mentions=_no_role_pings())
        embed = discord.Embed(title=f"{member}'s server banner", color=discord.Color.blurple())
        embed.set_image(url=guild_banner.url)
        await ctx.send(embed=embed, allowed_mentions=_no_role_pings())

    # ---------- role management ----------

    @commands.hybrid_group(name="role", aliases=["r"], invoke_without_command=True)
    @commands.has_permissions(manage_roles=True)
    @app_commands.describe(member="Member to give/remove the role from", role="Role to toggle (name, partial name, mention, or ID)")
    async def role(self, ctx: commands.Context, member: discord.Member, *, role: str):
        found_role = await find_role(ctx.guild, role)
        if found_role is None:
            return await ctx.send(f"Couldn't find a role matching `{role}`.", allowed_mentions=_no_role_pings())

        ok, error = hierarchy_ok(ctx, member)
        if not ok:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        if found_role.position >= ctx.guild.me.top_role.position:
            return await ctx.send("That role is higher than or equal to my own top role — I can't manage it.", allowed_mentions=_no_role_pings())
        if found_role in member.roles:
            await member.remove_roles(found_role, reason=f"Toggled by {ctx.author}")
            await _bleed_role_embed(
                ctx,
                f"➖ {ctx.author.mention}: Removed {found_role.mention} from {member.mention}",
            )
        else:
            await member.add_roles(found_role, reason=f"Toggled by {ctx.author}")
            await _bleed_role_embed(
                ctx,
                f"➕ {ctx.author.mention}: Added {found_role.mention} to {member.mention}",
            )

    @role.command(name="create")
    @app_commands.describe(name="Name for the new role", color="Hex color, e.g. #ff0000 (optional)")
    async def role_create(self, ctx: commands.Context, name: str, color: str = None):
        role_color = discord.Color.default()
        if color:
            try:
                role_color = discord.Color(int(color.lstrip("#"), 16))
            except ValueError:
                return await ctx.send("That doesn't look like a valid hex color, e.g. `#ff0000`.", allowed_mentions=_no_role_pings())
        new_role = await ctx.guild.create_role(name=name, color=role_color, reason=f"Created by {ctx.author}")
        await ctx.send(f"Created role {new_role.mention}.", allowed_mentions=_no_role_pings())

    @role.command(name="name")
    @app_commands.describe(role="Role to rename", new_name="New name")
    async def role_name(self, ctx: commands.Context, role: discord.Role, *, new_name: str):
        if role.position >= ctx.guild.me.top_role.position:
            return await ctx.send("That role is higher than or equal to my own top role — I can't manage it.", allowed_mentions=_no_role_pings())
        await role.edit(name=new_name, reason=f"Renamed by {ctx.author}")
        await ctx.send(f"Role renamed to **{new_name}**.", allowed_mentions=_no_role_pings())

    @role.command(name="icon")
    @commands.has_permissions(manage_roles=True)
    @commands.bot_has_permissions(manage_roles=True)
    @app_commands.describe(role="Role to set an icon on", icon="An emoji (built-in or custom), or a direct image URL")
    async def role_icon(self, ctx: commands.Context, role: str, *, icon: str):
        """Set a role's icon from an emoji (built-in or custom) or a direct
        image URL — needs enough server boosts to unlock role icons."""
        found_role = await find_role(ctx.guild, role)
        if found_role is None:
            return await ctx.send(f"Couldn't find a role matching `{role}`.", allowed_mentions=_no_role_pings())
        error = self._role_manageable(ctx, found_role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        if "ROLE_ICONS" not in ctx.guild.features:
            return await ctx.send("This server doesn't have enough boosts to unlock role icons.", allowed_mentions=_no_role_pings())

        icon = icon.strip()
        custom = CUSTOM_EMOJI_RE.fullmatch(icon)
        try:
            if custom:
                animated = custom.group(1) == "a"
                if animated:
                    return await ctx.send(
                        "Role icons can't be animated — use a static custom emoji, "
                        "a built-in emoji, or an image URL instead.",
                        allowed_mentions=_no_role_pings(),
                    )
                emoji_url = f"https://cdn.discordapp.com/emojis/{custom.group(3)}.png"
                import aiohttp
                async with aiohttp.ClientSession() as session:
                    async with session.get(emoji_url) as resp:
                        if resp.status != 200:
                            return await ctx.send("Couldn't download that emoji.", allowed_mentions=_no_role_pings())
                        display_icon = await resp.read()
            elif icon.lower().startswith(("http://", "https://")):
                import aiohttp
                async with aiohttp.ClientSession() as session:
                    async with session.get(icon) as resp:
                        if resp.status != 200:
                            return await ctx.send("Couldn't download that image.", allowed_mentions=_no_role_pings())
                        display_icon = await resp.read()
            else:
                # Anything else is treated as a built-in unicode emoji —
                # discord.py accepts that directly as display_icon.
                display_icon = icon
            await found_role.edit(display_icon=display_icon, reason=f"Icon set by {ctx.author}")
            await ctx.send(f"Icon set for {found_role.mention}.", allowed_mentions=_no_role_pings())
        except discord.HTTPException as e:
            await ctx.send(f"Couldn't set that icon: {e}", allowed_mentions=_no_role_pings())

    # ---------- more role tools ----------

    def _role_manageable(self, ctx: commands.Context, role: discord.Role) -> str | None:
        if role.is_default() or role.managed:
            return "That role can't be managed (it's @everyone or an integration role)."
        if role >= ctx.guild.me.top_role:
            return "That role is higher than or equal to my own top role — I can't manage it."
        if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
            return "You can't manage a role that's higher than or equal to your own top role."
        return None

    @role.command(name="add", description="Give a role to a member.")
    @commands.has_permissions(manage_roles=True)
    @app_commands.describe(member="Member to give the role to", role="Role to add")
    async def role_add(self, ctx: commands.Context, member: discord.Member, role: discord.Role):
        error = self._role_manageable(ctx, role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        await member.add_roles(role, reason=f"Added by {ctx.author}")
        await ctx.send(f"➕ Added {role.mention} to {member.mention}.", allowed_mentions=_no_role_pings())

    @role.command(name="remove", description="Take a role from a member.")
    @commands.has_permissions(manage_roles=True)
    @app_commands.describe(member="Member to take the role from", role="Role to remove")
    async def role_remove(self, ctx: commands.Context, member: discord.Member, role: discord.Role):
        error = self._role_manageable(ctx, role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        await member.remove_roles(role, reason=f"Removed by {ctx.author}")
        await ctx.send(f"➖ Removed {role.mention} from {member.mention}.", allowed_mentions=_no_role_pings())

    @role.command(name="delete", description="Delete a role.")
    @commands.has_permissions(manage_roles=True)
    async def role_delete(self, ctx: commands.Context, *, role: discord.Role):
        error = self._role_manageable(ctx, role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        name = role.name
        await role.delete(reason=f"Deleted by {ctx.author}")
        await ctx.send(f"🗑️ Deleted role **{name}**.")

    @role.command(name="color", aliases=["colour"], description="Change a role's color (hex).")
    @commands.has_permissions(manage_roles=True)
    @app_commands.describe(role="Role to recolor", color="Hex color, e.g. #ff0000")
    async def role_color(self, ctx: commands.Context, role: discord.Role, color: str):
        error = self._role_manageable(ctx, role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        try:
            value = discord.Color(int(color.lstrip("#"), 16))
        except ValueError:
            return await ctx.send("That doesn't look like a valid hex color, e.g. `#ff0000`.")
        await role.edit(color=value, reason=f"Recolored by {ctx.author}")
        await ctx.send(f"🎨 Updated the color of {role.mention}.", allowed_mentions=_no_role_pings())

    @role.command(name="hoist", description="Toggle showing a role separately in the member list.")
    @commands.has_permissions(manage_roles=True)
    async def role_hoist(self, ctx: commands.Context, *, role: discord.Role):
        error = self._role_manageable(ctx, role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        await role.edit(hoist=not role.hoist, reason=f"Hoist toggled by {ctx.author}")
        await ctx.send(f"{role.mention} is now {'hoisted' if not role.hoist else 'not hoisted'}.", allowed_mentions=_no_role_pings())

    @role.command(name="mentionable", description="Toggle whether anyone can @mention a role.")
    @commands.has_permissions(manage_roles=True)
    async def role_mentionable(self, ctx: commands.Context, *, role: discord.Role):
        error = self._role_manageable(ctx, role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        await role.edit(mentionable=not role.mentionable, reason=f"Toggled by {ctx.author}")
        await ctx.send(f"{role.mention} is now {'mentionable' if not role.mentionable else 'not mentionable'}.", allowed_mentions=_no_role_pings())

    async def _bulk_role(self, ctx: commands.Context, role: discord.Role, members: list[discord.Member]):
        error = self._role_manageable(ctx, role)
        if error:
            return await ctx.send(error, allowed_mentions=_no_role_pings())
        targets = [m for m in members if role not in m.roles]
        if not targets:
            return await ctx.send("Everyone in that group already has the role.")
        status = await ctx.send(f"Adding {role.mention} to {len(targets)} member(s)…", allowed_mentions=_no_role_pings())
        done = 0
        for member in targets:
            try:
                await member.add_roles(role, reason=f"Bulk add by {ctx.author}")
                done += 1
            except discord.HTTPException:
                pass
        await status.edit(content=f"✅ Gave {role.mention} to {done}/{len(targets)} member(s).")

    @role.command(name="humans", aliases=["all"], description="Give a role to every human member who doesn't have it.")
    @commands.has_permissions(administrator=True)
    async def role_humans(self, ctx: commands.Context, *, role: discord.Role):
        if ctx.interaction:
            await ctx.interaction.response.defer()
        await self._bulk_role(ctx, role, [m for m in ctx.guild.members if not m.bot])

    @role.command(name="bots", description="Give a role to every bot that doesn't have it.")
    @commands.has_permissions(administrator=True)
    async def role_bots(self, ctx: commands.Context, *, role: discord.Role):
        if ctx.interaction:
            await ctx.interaction.response.defer()
        await self._bulk_role(ctx, role, [m for m in ctx.guild.members if m.bot])

    @role.command(name="has", description="Give a role to everyone who already has another role.")
    @commands.has_permissions(administrator=True)
    @app_commands.describe(has="Members with this role…", give="…get this role")
    async def role_has(self, ctx: commands.Context, has: discord.Role, give: discord.Role):
        await self._bulk_role(ctx, give, list(has.members))


async def setup(bot: commands.Bot):
    await bot.add_cog(Utility(bot))
