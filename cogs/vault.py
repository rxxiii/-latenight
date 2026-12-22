"""Verification checkpoint + server backups.

Verification: a button in a channel -> captcha image -> role. No IPs, emails or
OAuth tokens are collected; everything stays inside Discord.

Backups: roles, channels, permissions, settings and each member's roles. Restore
re-creates anything that is missing (never deletes) and re-applies member roles
as people (re)join.
"""
import asyncio
import io
import json
import logging
import re
import random
import time
import zlib
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database import db
from cogs import style

_log = logging.getLogger("bleedclone")

CAPTCHA_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CAPTCHA_TTL = 180
MAX_ATTEMPTS = 3
LOCKOUT_SECONDS = 300
MAX_BACKUPS = 10
BACKUP_VERSION = 1


def _row(row, key, default=None):
    try:
        v = row[key]
    except (IndexError, KeyError, TypeError):
        return default
    return default if v is None else v


def _make_captcha(code: str) -> Optional[io.BytesIO]:
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageFont
    except Exception:
        return None
    w, h = 300, 110
    img = Image.new("RGB", (w, h), (random.randint(20, 50),) * 3)
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=56)
    except TypeError:
        font = ImageFont.load_default()
    for _ in range(14):  # noise lines
        d.line([(random.randint(0, w), random.randint(0, h)), (random.randint(0, w), random.randint(0, h))],
               fill=tuple(random.randint(70, 150) for _ in range(3)), width=random.randint(1, 3))
    for _ in range(250):  # speckles
        d.point((random.randint(0, w), random.randint(0, h)), fill=tuple(random.randint(90, 200) for _ in range(3)))
    x = 14
    for ch in code:
        tile = Image.new("RGBA", (62, 90), (0, 0, 0, 0))
        ImageDraw.Draw(tile).text((8, 6), ch, font=font,
                                  fill=tuple(random.randint(190, 255) for _ in range(3)) + (255,))
        tile = tile.rotate(random.randint(-25, 25), expand=True, resample=Image.BICUBIC)
        img.paste(tile, (x, random.randint(0, 14)), tile)
        x += 54
    for _ in range(6):  # lines over the text
        d.line([(0, random.randint(0, h)), (w, random.randint(0, h))],
               fill=tuple(random.randint(120, 220) for _ in range(3)), width=2)
    img = img.filter(ImageFilter.SMOOTH)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


# --------------------------------------------------------------------------
# verification UI
# --------------------------------------------------------------------------

class CodeModal(discord.ui.Modal, title="Verification"):
    answer = discord.ui.TextInput(label="Type the code from the image", min_length=3, max_length=12)

    def __init__(self, cog: "Vault"):
        super().__init__(timeout=CAPTCHA_TTL)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.check_answer(interaction, str(self.answer.value))


class EnterCodeView(discord.ui.View):
    def __init__(self, cog: "Vault", user_id: int):
        super().__init__(timeout=CAPTCHA_TTL)
        self.cog = cog
        self.user_id = user_id

    @discord.ui.button(label="Enter code", style=discord.ButtonStyle.primary, emoji="⌨️")
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("This isn't your checkpoint.", ephemeral=True)
        await interaction.response.send_modal(CodeModal(self.cog))


class VerifyButtonView(discord.ui.View):
    """Persistent: survives restarts because of the fixed custom_id and timeout=None."""

    def __init__(self, cog: "Vault"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, emoji="✅", custom_id="vault:verify")
    async def verify(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.start_challenge(interaction)


class NotifyButtonView(discord.ui.View):
    def __init__(self, cog: "Vault"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Notify me if this server moves", style=discord.ButtonStyle.primary,
                       emoji="🔔", custom_id="vault:notify")
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            return
        g = interaction.guild
        await db.set_notify_config(g.id, g.owner_id, g.name)
        on = await db.notify_toggle(g.id, interaction.user.id)
        await interaction.response.send_message(
            "✅ **Added.** You've just been added to the notify list — if this server is ever lost I'll DM you "
            "**once** with the new invite. Press the button again to remove yourself."
            if on else
            "🔕 **Removed.** You were on the notify list and I've taken you off — I won't DM you.", ephemeral=True)


INVITE_RE = re.compile(r"^(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]{2,32}/?$")


class ConfirmRestoreView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=60)
        self.author_id = author_id
        self.confirmed: Optional[bool] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the person who ran the command can confirm.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Restore", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = False
        await interaction.response.defer()
        self.stop()


async def _is_admin(ctx: commands.Context) -> bool:
    if ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id:
        return True
    raise commands.MissingPermissions(["administrator"])


class Vault(commands.Cog):
    """Verification checkpoint and server backups."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.challenges: dict[tuple[int, int], dict] = {}
        self.lockouts: dict[tuple[int, int], float] = {}

    async def cog_load(self):
        self.bot.add_view(VerifyButtonView(self))
        self.bot.add_view(NotifyButtonView(self))
        self.auto_backup_loop.start()

    async def cog_unload(self):
        self.auto_backup_loop.cancel()

    # ======================================================================
    # verification
    # ======================================================================

    async def _log_verify(self, guild: discord.Guild, cfg, text: str):
        ch_id = _row(cfg, "log_channel_id")
        ch = guild.get_channel(ch_id) if ch_id else None
        if ch:
            try:
                await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def start_challenge(self, interaction: discord.Interaction):
        guild, member = interaction.guild, interaction.user
        cfg = await db.get_verify_config(guild.id) if guild else None
        if not cfg or not _row(cfg, "enabled", 1) or not _row(cfg, "role_id"):
            return await interaction.response.send_message("Verification isn't set up here.", ephemeral=True)
        role = guild.get_role(cfg["role_id"])
        if role is None:
            return await interaction.response.send_message("The verified role no longer exists — tell an admin.", ephemeral=True)
        if role in member.roles:
            return await interaction.response.send_message("You're already verified ✅", ephemeral=True)

        key = (guild.id, member.id)
        until = self.lockouts.get(key, 0)
        if until > time.time():
            return await interaction.response.send_message(
                f"Too many wrong answers. Try again in {int(until - time.time()) // 60 + 1} min.", ephemeral=True)

        if await db.verify_blacklist_get(guild.id, member.id):
            await self._log_verify(guild, cfg, f"⛔ Blacklisted user {member} (`{member.id}`) tried to verify.")
            return await interaction.response.send_message("You can't verify in this server.", ephemeral=True)

        min_age = _row(cfg, "min_age_days", 0)
        age_days = (discord.utils.utcnow() - member.created_at).days
        if min_age and age_days < min_age:
            await self._log_verify(guild, cfg, f"⛔ {member} (`{member.id}`) refused: account is {age_days}d old (min {min_age}d).")
            return await interaction.response.send_message(
                f"Your account must be at least **{min_age} days** old to verify here.", ephemeral=True)

        if not _row(cfg, "captcha", 0):
            return await self._grant(interaction, cfg)  # plain button: one press and you're in

        code = "".join(random.choice(CAPTCHA_CHARS) for _ in range(5))
        self.challenges[key] = {"code": code, "expires": time.time() + CAPTCHA_TTL, "attempts": 0}
        image = _make_captcha(code)
        view = EnterCodeView(self, member.id)
        if image:
            await interaction.response.send_message(
                "**Verification** — read the code in the image, then press **Enter code**.",
                file=discord.File(image, filename="captcha.png"), view=view, ephemeral=True)
        else:
            await interaction.response.send_message(
                f"**Verification** — press **Enter code** and type: `{code}`", view=view, ephemeral=True)

    async def check_answer(self, interaction: discord.Interaction, answer: str):
        guild, member = interaction.guild, interaction.user
        key = (guild.id, member.id)
        ch = self.challenges.get(key)
        if not ch or ch["expires"] < time.time():
            self.challenges.pop(key, None)
            return await interaction.response.send_message("That code expired — press **Verify** again.", ephemeral=True)
        cfg = await db.get_verify_config(guild.id)
        if answer.strip().upper().replace(" ", "") != ch["code"]:
            ch["attempts"] += 1
            if ch["attempts"] >= MAX_ATTEMPTS:
                self.challenges.pop(key, None)
                self.lockouts[key] = time.time() + LOCKOUT_SECONDS
                if cfg:
                    await self._log_verify(guild, cfg, f"⚠️ {member} (`{member.id}`) failed verification {MAX_ATTEMPTS} times — locked out 5 min.")
                return await interaction.response.send_message("Too many wrong answers. Locked for 5 minutes.", ephemeral=True)
            return await interaction.response.send_message(
                f"Wrong code ({MAX_ATTEMPTS - ch['attempts']} attempt(s) left). Press **Verify** for a new one.", ephemeral=True)

        self.challenges.pop(key, None)
        await self._grant(interaction, cfg)

    async def _grant(self, interaction: discord.Interaction, cfg):
        guild, member = interaction.guild, interaction.user
        role = guild.get_role(cfg["role_id"]) if cfg else None
        if role is None:
            return await interaction.response.send_message("Verified role is missing — tell an admin.", ephemeral=True)
        try:
            await member.add_roles(role, reason="Passed verification")
            unv = guild.get_role(_row(cfg, "unverified_role_id") or 0)
            if unv and unv in member.roles:
                await member.remove_roles(unv, reason="Passed verification")
        except discord.HTTPException:
            return await interaction.response.send_message(
                "I couldn't give you the role (my role must be above it). Tell an admin.", ephemeral=True)
        age = (discord.utils.utcnow() - member.created_at).days
        await self._log_verify(guild, cfg, f"✅ {member} (`{member.id}`) verified — account {age}d old.")
        await interaction.response.send_message(
            "You're verified ✅ Welcome!\n\n🔔 Optional: press the button below if you'd like a DM with a new "
            "invite should this server ever be lost.",
            view=NotifyButtonView(self), ephemeral=True)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        # 1) unverified role
        cfg = await db.get_verify_config(member.guild.id)
        if cfg and _row(cfg, "enabled", 1) and _row(cfg, "unverified_role_id"):
            role = member.guild.get_role(cfg["unverified_role_id"])
            if role:
                try:
                    await member.add_roles(role, reason="Awaiting verification")
                except discord.HTTPException:
                    pass
        # 2) roles saved from a backup restore
        raw = await db.pop_pending_restore(member.guild.id, member.id)
        if raw:
            try:
                names = json.loads(raw)
            except ValueError:
                return
            roles = [r for r in member.guild.roles if r.name in names and not r.managed
                     and r < member.guild.me.top_role and r != member.guild.default_role]
            if roles:
                try:
                    await member.add_roles(*roles, reason="Backup restore")
                except discord.HTTPException:
                    pass

    # ---------- verify commands ----------

    @commands.hybrid_group(name="verify", invoke_without_command=True,
                           description="Verification checkpoint: captcha button that gives a role.",
                           extras={"example": "verify setup #verify @Member", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def verify(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    @verify.command(name="setup", description="Post the verification button in a channel and choose the role it gives.")
    @commands.has_permissions(manage_guild=True)
    @commands.bot_has_permissions(manage_roles=True, send_messages=True, embed_links=True)
    @app_commands.describe(channel="Channel for the verify button", role="Role given after verifying")
    async def verify_setup(self, ctx: commands.Context, channel: discord.TextChannel, role: discord.Role):
        if role >= ctx.guild.me.top_role or role.managed or role == ctx.guild.default_role:
            return await ctx.send("I can't hand out that role — pick one below my highest role.")
        cfg = await db.get_verify_config(ctx.guild.id)
        embed = discord.Embed(
            title=_row(cfg, "title") or "Verification required",
            description=_row(cfg, "description") or "Press **Verify** to get access to the server.",
            color=discord.Color.green(),
        )
        try:
            msg = await channel.send(embed=embed, view=VerifyButtonView(self))
        except discord.HTTPException:
            return await ctx.send("I can't post in that channel.")
        await db.set_verify_config(ctx.guild.id, channel_id=channel.id, message_id=msg.id, role_id=role.id, enabled=1)
        await style.ok(ctx, f"Verification set up in {channel.mention} → gives {role.mention}. "
                       f"Tip: hide your other channels from @everyone and show them to {role.mention}, "
                       f"and set `verify unverified @role` if you use an unverified role.")

    @verify.command(name="text", description="Change the verification message title and description.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(title="Embed title", description="Embed description")
    async def verify_text(self, ctx: commands.Context, title: str, *, description: str):
        cfg = await db.get_verify_config(ctx.guild.id)
        if not cfg or not cfg["channel_id"]:
            return await ctx.send("Run `verify setup` first.")
        await db.set_verify_config(ctx.guild.id, title=title[:256], description=description[:4000])
        ch = ctx.guild.get_channel(cfg["channel_id"])
        try:
            msg = await ch.fetch_message(cfg["message_id"])
            await msg.edit(embed=discord.Embed(title=title[:256], description=description[:4000], color=discord.Color.green()))
        except (discord.HTTPException, AttributeError):
            pass
        await style.ok(ctx, "Verification message updated.")

    @verify.command(name="unverified", description="Role given to new members until they verify (omit to disable).")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(role="Unverified role, or leave empty to turn off")
    async def verify_unverified(self, ctx: commands.Context, role: Optional[discord.Role] = None):
        await db.set_verify_config(ctx.guild.id, unverified_role_id=role.id if role else None)
        await style.ok(ctx, f"New members get {role.mention} until they verify." if role else "Unverified role disabled.")

    @verify.command(name="log", description="Channel that records verifications and refusals (omit to disable).")
    @commands.has_permissions(manage_guild=True)
    async def verify_log(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        await db.set_verify_config(ctx.guild.id, log_channel_id=channel.id if channel else None)
        await style.ok(ctx, f"Verification log → {channel.mention}" if channel else "Verification log disabled.")

    @verify.command(name="minage", description="Minimum account age (days) required to verify. 0 = off.")
    @commands.has_permissions(manage_guild=True)
    async def verify_minage(self, ctx: commands.Context, days: app_commands.Range[int, 0, 365]):
        await db.set_verify_config(ctx.guild.id, min_age_days=days)
        await style.ok(ctx, f"Accounts younger than **{days} days** can't verify." if days else "Account-age check off.")

    @verify.command(name="captcha", description="Require a captcha code (on) or just a button press (off, default).")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(state="on or off")
    async def verify_captcha(self, ctx: commands.Context, state: bool):
        await db.set_verify_config(ctx.guild.id, captcha=int(state))
        await style.ok(ctx, "Members must solve a captcha code." if state else "Verification is now just a button press — no code to type.")

    @verify.command(name="manual", description="Verify a member without the captcha.")
    @commands.has_permissions(manage_roles=True)
    async def verify_manual(self, ctx: commands.Context, member: discord.Member):
        cfg = await db.get_verify_config(ctx.guild.id)
        role = ctx.guild.get_role(cfg["role_id"]) if cfg and cfg["role_id"] else None
        if not role:
            return await ctx.send("Verification isn't set up.")
        try:
            await member.add_roles(role, reason=f"Manually verified by {ctx.author}")
            unv = ctx.guild.get_role(_row(cfg, "unverified_role_id") or 0)
            if unv and unv in member.roles:
                await member.remove_roles(unv)
        except discord.HTTPException:
            return await ctx.send("I couldn't change their roles (check my role position).")
        await style.ok(ctx, f"Verified {member.mention}.")

    @verify.command(name="off", description="Turn verification off and remove its settings.")
    @commands.has_permissions(manage_guild=True)
    async def verify_off(self, ctx: commands.Context):
        await db.delete_verify_config(ctx.guild.id)
        await style.ok(ctx, "Verification turned off. (The old button message will say it isn't set up.)")

    @verify.command(name="config", description="Show the verification settings.")
    @commands.has_permissions(manage_guild=True)
    async def verify_config(self, ctx: commands.Context):
        cfg = await db.get_verify_config(ctx.guild.id)
        if not cfg:
            return await ctx.send("Verification isn't set up. Use `verify setup #channel @role`.")
        g = ctx.guild
        fmt = lambda i, kind: (f"<#{i}>" if kind == "c" else f"<@&{i}>") if i else "—"
        embed = discord.Embed(title="Verification", color=discord.Color.green())
        embed.add_field(name="Channel", value=fmt(cfg["channel_id"], "c"))
        embed.add_field(name="Verified role", value=fmt(cfg["role_id"], "r"))
        embed.add_field(name="Unverified role", value=fmt(cfg["unverified_role_id"], "r"))
        embed.add_field(name="Log channel", value=fmt(cfg["log_channel_id"], "c"))
        embed.add_field(name="Captcha", value="on" if _row(cfg, "captcha", 0) else "off (button only)")
        embed.add_field(name="Min account age", value=f"{cfg['min_age_days'] or 0} days")
        embed.add_field(name="Blacklisted", value=str(len(await db.verify_blacklist_list(g.id))))
        await ctx.send(embed=embed)

    @verify.group(name="blacklist", invoke_without_command=True, description="Users who can never pass verification.")
    @commands.has_permissions(manage_guild=True)
    async def verify_blacklist(self, ctx: commands.Context):
        rows = await db.verify_blacklist_list(ctx.guild.id)
        if not rows:
            return await ctx.send("Nobody is blacklisted from verifying.")
        await ctx.send("**Verify blacklist:**\n" + "\n".join(
            f"<@{r['user_id']}> (`{r['user_id']}`)" + (f" — {r['reason']}" if r["reason"] else "") for r in rows)[:1900])

    @verify_blacklist.command(name="add", description="Block a user ID from verifying.")
    @commands.has_permissions(manage_guild=True)
    async def verify_blacklist_add(self, ctx: commands.Context, user: discord.User, *, reason: Optional[str] = None):
        await db.verify_blacklist_add(ctx.guild.id, user.id, reason)
        await ctx.send(f"⛔ **{user}** can no longer verify here.")

    @verify_blacklist.command(name="remove", description="Allow a user to verify again.")
    @commands.has_permissions(manage_guild=True)
    async def verify_blacklist_remove(self, ctx: commands.Context, user: discord.User):
        n = await db.verify_blacklist_remove(ctx.guild.id, user.id)
        await style.ok(ctx, "Removed." if n else "They weren't blacklisted.")

    # ======================================================================
    # backups
    # ======================================================================

    @staticmethod
    def _snapshot(guild: discord.Guild) -> dict:
        def ow_list(channel):
            out = []
            for target, ow in channel.overwrites.items():
                if isinstance(target, discord.Role):
                    allow, deny = ow.pair()
                    out.append({"role": "@everyone" if target.is_default() else target.name,
                                "allow": allow.value, "deny": deny.value})
            return out

        roles = [{
            "name": r.name, "color": r.color.value, "perms": r.permissions.value, "hoist": r.hoist,
            "mentionable": r.mentionable, "position": r.position,
        } for r in guild.roles if not r.is_default() and not r.managed]

        channels = []
        for c in guild.channels:
            if isinstance(c, discord.Thread):
                continue
            entry = {
                "type": c.type.value, "name": c.name, "position": c.position,
                "category": c.category.name if c.category else None,
                "overwrites": ow_list(c),
            }
            if isinstance(c, discord.TextChannel):
                entry.update(topic=c.topic, nsfw=c.nsfw, slowmode=c.slowmode_delay)
            elif isinstance(c, (discord.VoiceChannel, discord.StageChannel)):
                entry.update(bitrate=min(c.bitrate, 96000), user_limit=c.user_limit)
            elif isinstance(c, discord.ForumChannel):
                entry.update(topic=c.topic, nsfw=c.nsfw)
            channels.append(entry)

        members = {}
        for m in guild.members:
            if m.bot:
                continue
            names = [r.name for r in m.roles if not r.is_default() and not r.managed]
            if names:
                members[str(m.id)] = names

        return {
            "v": BACKUP_VERSION,
            "guild": {"id": guild.id, "name": guild.name,
                      "verification_level": guild.verification_level.value,
                      "member_count": guild.member_count},
            "roles": roles, "channels": channels, "members": members,
        }

    async def _create_backup(self, guild: discord.Guild, name: str, auto=False) -> int:
        snap = await asyncio.to_thread(lambda: zlib.compress(json.dumps(self._snapshot(guild)).encode(), 6))
        backup_id = await db.add_backup(guild.id, name, snap, auto=auto)
        if auto:
            await db.trim_auto_backups(guild.id, keep=5)
        return backup_id

    @staticmethod
    def _load(row) -> dict:
        return json.loads(zlib.decompress(row["data"]).decode())

    @commands.hybrid_group(name="backup", invoke_without_command=True,
                           description="Back up and restore your server's roles, channels and member roles.",
                           extras={"example": "backup create", "perms": "Administrator"})
    @commands.check(_is_admin)
    async def backup(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    @backup.command(name="create", description="Save a backup of this server now.")
    @commands.check(_is_admin)
    @app_commands.describe(name="Optional label")
    async def backup_create(self, ctx: commands.Context, *, name: Optional[str] = None):
        existing = [b for b in await db.list_backups(ctx.guild.id) if not b["auto"]]
        if len(existing) >= MAX_BACKUPS:
            return await ctx.send(f"You already have {MAX_BACKUPS} manual backups — delete one with `backup delete <id>`.")
        async with ctx.typing():
            bid = await self._create_backup(ctx.guild, (name or "manual")[:60])
        await style.ok(ctx, f"Backup **#{bid}** saved. Restore it any time with `backup restore {bid}`.")

    @backup.command(name="list", description="Show this server's backups.")
    @commands.check(_is_admin)
    async def backup_list(self, ctx: commands.Context):
        rows = await db.list_backups(ctx.guild.id)
        if not rows:
            return await ctx.send("No backups yet. Make one with `backup create`.")
        lines = [f"**#{r['id']}** · {r['name'] or 'backup'}{' (auto)' if r['auto'] else ''} · "
                 f"<t:{int(r['created_at'])}:R> · {r['size'] // 1024 + 1} KB" for r in rows[:20]]
        await ctx.send("\n".join(lines))

    @backup.command(name="info", description="See what's inside a backup.")
    @commands.check(_is_admin)
    async def backup_info(self, ctx: commands.Context, backup_id: int):
        row = await db.get_backup(backup_id)
        if not row or row["guild_id"] != ctx.guild.id:
            return await ctx.send("No backup with that ID in this server.")
        d = self._load(row)
        cats = sum(1 for c in d["channels"] if c["type"] == discord.ChannelType.category.value)
        await ctx.send(
            f"**#{backup_id}** from **{d['guild']['name']}** — <t:{int(row['created_at'])}:f>\n"
            f"{len(d['roles'])} roles · {len(d['channels']) - cats} channels · {cats} categories · "
            f"{len(d['members'])} members' roles")

    @backup.command(name="delete", description="Delete a backup.")
    @commands.check(_is_admin)
    async def backup_delete(self, ctx: commands.Context, backup_id: int):
        n = await db.delete_backup(ctx.guild.id, backup_id)
        await ctx.send("🗑️ Deleted." if n else "No backup with that ID in this server.")

    @backup.command(name="auto", description="Automatic backups every N hours (0 = off).")
    @commands.check(_is_admin)
    @app_commands.describe(hours="1-168, or 0 to turn off")
    async def backup_auto(self, ctx: commands.Context, hours: app_commands.Range[int, 0, 168]):
        await db.set_backup_settings(ctx.guild.id, auto_hours=hours, last_auto=0)
        await style.ok(ctx, f"Auto-backup every **{hours}h** (keeps the newest 5)." if hours else "Auto-backup off.")

    @backup.command(name="restore", description="Re-create missing roles/channels and restore member roles from a backup.")
    @commands.check(_is_admin)
    @app_commands.describe(backup_id="Backup ID from `backup list`")
    async def backup_restore(self, ctx: commands.Context, backup_id: int):
        row = await db.get_backup(backup_id)
        if not row:
            return await ctx.send("No backup with that ID.")
        # a backup can be restored into another server only by its owner
        if row["guild_id"] != ctx.guild.id and ctx.author.id != ctx.guild.owner_id:
            return await ctx.send("Only this server's owner can restore a backup made in a different server.")
        if row["guild_id"] != ctx.guild.id:
            src = self.bot.get_guild(row["guild_id"])
            if src is not None and src.owner_id != ctx.author.id:
                return await ctx.send("That backup belongs to another server you don't own.")
        perms = ctx.guild.me.guild_permissions
        if not (perms.manage_roles and perms.manage_channels):
            return await ctx.send("I need **Manage Roles** and **Manage Channels** to restore.")
        data = self._load(row)
        view = ConfirmRestoreView(ctx.author.id)
        prompt = await ctx.send(
            f"Restore backup **#{backup_id}** (**{data['guild']['name']}**) into **{ctx.guild.name}**?\n"
            f"I will **create** missing roles/channels and give members their roles back. "
            f"I will **not** delete or rename anything.", view=view)
        await view.wait()
        if not view.confirmed:
            return await prompt.edit(content="Restore cancelled.", view=None)
        await prompt.edit(content="⏳ Restoring… this can take a few minutes.", view=None)
        report = await self._restore(ctx.guild, data, ctx.author)
        await prompt.edit(content=report)

    async def _restore(self, guild: discord.Guild, data: dict, actor) -> str:
        reason = f"Backup restore by {actor}"
        made_roles = made_channels = given = 0
        top = guild.me.top_role

        # --- roles (lowest position first so order is preserved) ---
        for r in sorted(data["roles"], key=lambda x: x["position"]):
            if discord.utils.get(guild.roles, name=r["name"]):
                continue
            try:
                perms = discord.Permissions(r["perms"] & guild.me.guild_permissions.value)
                await guild.create_role(name=r["name"], colour=discord.Colour(r["color"]), permissions=perms,
                                        hoist=r["hoist"], mentionable=r["mentionable"], reason=reason)
                made_roles += 1
                await asyncio.sleep(0.4)
            except discord.HTTPException:
                pass

        by_name = {r.name: r for r in guild.roles}

        def overwrites_for(entries):
            out = {}
            for e in entries:
                role = guild.default_role if e["role"] == "@everyone" else by_name.get(e["role"])
                if role is not None:
                    out[role] = discord.PermissionOverwrite.from_pair(
                        discord.Permissions(e["allow"]), discord.Permissions(e["deny"]))
            return out

        # --- categories, then the rest ---
        cat_type = discord.ChannelType.category.value
        categories = {c.name: c for c in guild.categories}
        for c in sorted((c for c in data["channels"] if c["type"] == cat_type), key=lambda x: x["position"]):
            if c["name"] in categories:
                continue
            try:
                categories[c["name"]] = await guild.create_category(
                    c["name"], overwrites=overwrites_for(c["overwrites"]), reason=reason)
                made_channels += 1
                await asyncio.sleep(0.4)
            except discord.HTTPException:
                pass

        for c in sorted((c for c in data["channels"] if c["type"] != cat_type), key=lambda x: x["position"]):
            cat = categories.get(c["category"]) if c["category"] else None
            siblings = cat.channels if cat else [x for x in guild.channels if x.category is None]
            if any(x.name == c["name"] and x.type.value == c["type"] for x in siblings):
                continue
            try:
                kwargs = {"category": cat, "overwrites": overwrites_for(c["overwrites"]), "reason": reason}
                t = discord.ChannelType(c["type"])
                if t == discord.ChannelType.text:
                    await guild.create_text_channel(c["name"], topic=c.get("topic"), nsfw=c.get("nsfw", False),
                                                    slowmode_delay=c.get("slowmode", 0), **kwargs)
                elif t == discord.ChannelType.voice:
                    await guild.create_voice_channel(c["name"], bitrate=min(c.get("bitrate", 64000), int(guild.bitrate_limit)),
                                                     user_limit=c.get("user_limit", 0), **kwargs)
                elif t == discord.ChannelType.stage_voice:
                    await guild.create_stage_channel(c["name"], **kwargs)
                elif t == discord.ChannelType.forum:
                    await guild.create_forum(c["name"], topic=c.get("topic") or "", nsfw=c.get("nsfw", False), **kwargs)
                elif t == discord.ChannelType.news:
                    await guild.create_text_channel(c["name"], topic=c.get("topic"), news=True, **kwargs)
                else:
                    continue
                made_channels += 1
                await asyncio.sleep(0.4)
            except discord.HTTPException:
                pass

        # --- member roles: apply now if present, otherwise when they (re)join ---
        by_name = {r.name: r for r in guild.roles}
        pending = 0
        for uid, names in data["members"].items():
            member = guild.get_member(int(uid))
            if member is None:
                await db.save_pending_restore(guild.id, int(uid), json.dumps(names))
                pending += 1
                continue
            roles = [by_name[n] for n in names if n in by_name and by_name[n] not in member.roles
                     and by_name[n] < top and not by_name[n].managed]
            if roles:
                try:
                    await member.add_roles(*roles, reason=reason)
                    given += 1
                    await asyncio.sleep(0.3)
                except discord.HTTPException:
                    pass
        await db.commit()

        return (f"✅ **Restore finished.** Created **{made_roles}** role(s) and **{made_channels}** channel(s); "
                f"re-applied roles to **{given}** member(s). **{pending}** member(s) aren't here — they get their "
                f"roles back automatically when they join. (Members must rejoin on their own; I can't pull them in.)")


    # ======================================================================
    # opt-in "the server moved" notifications
    # ======================================================================

    @commands.hybrid_group(name="notify", invoke_without_command=True,
                           description="Opt-in list: members who want a DM with a new invite if the server is lost.",
                           extras={"example": "notify setup #announcements", "perms": "Bot owner"})
    @commands.is_owner()
    async def notify(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    @notify.command(name="setup", description="[Bot owner] Post the opt-in button members press to join the notify list.")
    @commands.is_owner()
    @commands.bot_has_permissions(send_messages=True, embed_links=True)
    async def notify_setup(self, ctx: commands.Context, channel: discord.TextChannel):
        await db.set_notify_config(ctx.guild.id, ctx.guild.owner_id, ctx.guild.name)
        embed = discord.Embed(
            title="Stay connected 🔔",
            description=("Press the button if you'd like a DM with a new invite should this server ever be lost. "
                         "I'll only message you if that happens, "
                         "Press again anytime to leave the list."),
            color=discord.Color.blurple())
        try:
            await channel.send(embed=embed, view=NotifyButtonView(self))
        except discord.HTTPException:
            return await ctx.send("I can't post in that channel.")
        await style.ok(ctx, f"Opt-in button posted in {channel.mention}.")

    @notify.command(name="list", description="[Bot owner] Show who is on the opt-in notify list.")
    @commands.is_owner()
    async def notify_list_cmd(self, ctx: commands.Context):
        users = await db.notify_list(ctx.guild.id)
        if not users:
            return await ctx.send("Nobody has opted in yet. Post the button with `notify setup #channel`.")
        lines = []
        for uid in users:
            m = ctx.guild.get_member(uid)
            lines.append(f"{m.mention if m else '*(left)*'} `{uid}`")
        text = "\n".join(lines)
        if len(text) > 1800:
            return await ctx.send(
                f"🔔 **{len(users)}** opted in.",
                file=discord.File(io.BytesIO("\n".join(str(u) for u in users).encode()), filename="notify_list.txt"))
        await ctx.send(f"🔔 **{len(users)}** opted in:\n{text}", allowed_mentions=discord.AllowedMentions.none())

    @notify.command(name="add", description="[Bot owner] Add members who asked to join the notify list (comma-separated, max 25).")
    @commands.is_owner()
    @app_commands.describe(members="Member IDs or mentions, separated by commas")
    async def notify_add(self, ctx: commands.Context, *, members: str):
        ids = list(dict.fromkeys(int(x) for x in re.findall(r"\d{15,20}", members)))
        if not ids:
            return await ctx.send("Give me member IDs or mentions, separated by commas.")
        if len(ids) > 1500:
            return await ctx.send("Add at most 25 at a time — and only people who've asked to be on the list. "
                                  "For everyone else, use the 🔔 opt-in button (`notify setup`).")
        # A cache-miss ID now falls through to a real fetch_member() API call
        # (see below), and with enough of those in one batch this can take
        # well past Discord's 3-second interaction window and well past
        # fetch_member's own per-route rate limit. Defer first so a slash
        # invocation doesn't show "the application did not respond" while
        # this is still working through the list; prefix invocations don't
        # have that 3-second clock, so leave them alone.
        await ctx.defer() if ctx.interaction else None
        await db.set_notify_config(ctx.guild.id, ctx.guild.owner_id, ctx.guild.name)
        have = set(await db.notify_list(ctx.guild.id))
        added, already, missing = [], [], []
        for uid in ids:
            member = ctx.guild.get_member(uid)
            if member is None:
                # Not in the local member cache - this does NOT mean they've left
                # the server. The cache can be incomplete right after a restart
                # (chunking still catching up) or for a member Discord just never
                # handed us gateway events for. Confirm against the API itself
                # before telling the owner someone "isn't in this server" - a
                # cache miss is not proof of that.
                try:
                    member = await ctx.guild.fetch_member(uid)
                except discord.NotFound:
                    member = None
                except discord.HTTPException:
                    member = None
            if member is None:
                missing.append(uid)
            elif uid in have:
                already.append(uid)
            else:
                await db.notify_toggle(ctx.guild.id, uid)
                added.append(uid)
        parts = [f"✅ Added **{len(added)}**."]
        if already:
            parts.append(f"{len(already)} already on the list.")
        if missing:
            parts.append(f"{len(missing)} aren't in this server: " + ", ".join(f"`{m}`" for m in missing[:10]))
        parts.append("Only add people who've asked to be on it.")
        await ctx.send(" ".join(parts))

    @notify.command(name="remove", description="[Bot owner] Remove a member from the notify list.")
    @commands.is_owner()
    async def notify_remove(self, ctx: commands.Context, user: discord.User):
        if user.id not in await db.notify_list(ctx.guild.id):
            return await ctx.send("They aren't on the list.")
        await db.notify_toggle(ctx.guild.id, user.id)
        await style.ok(ctx, "Removed.")

    @notify.command(name="count", description="[Bot owner] How many members are on the notify list.")
    @commands.is_owner()
    async def notify_count(self, ctx: commands.Context):
        await ctx.send(f"🔔 **{len(await db.notify_list(ctx.guild.id))}** member(s) have opted in.")

    @notify.command(name="send", description="[Bot owner] DM opted-in members the new invite because the server moved.")
    @commands.is_owner()
    @app_commands.describe(invite="discord.gg invite to the NEW server",
                           source_server_id="ID of the old server (leave empty for this one)")
    async def notify_send(self, ctx: commands.Context, invite: str, source_server_id: Optional[str] = None):
        invite = invite.strip().strip("<>")
        if not INVITE_RE.match(invite):
            return await ctx.send("Give me a plain Discord invite like `https://discord.gg/abc123`.")
        src_id = int(source_server_id) if source_server_id and source_server_id.isdigit() else ctx.guild.id
        cfg = await db.get_notify_config(src_id)
        if not cfg:
            return await ctx.send("No notify list exists for that server.")
        users = await db.notify_list(src_id)
        if not users:
            return await ctx.send("Nobody is on the list.")
        await ctx.send(f"📨 Messaging **{len(users)}** opted-in member(s) — this takes about {len(users) * 2 // 60 + 1} min.")
        sent = failed = skipped = 0
        for uid in users:
            if self.bot.user and uid == self.bot.user.id:
                skipped += 1
                continue
            try:
                user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                if user.bot:
                    skipped += 1
                    continue
                await user.send(
                    f"👋 You asked to be told if **{cfg['name']}** was ever lost — it has moved.\n"
                    f"New invite: {invite}\n"
                    f"Your old roles come back automatically when you join. "
                    f"Reply **stop** and I'll never message you about this again.")
                sent += 1
            except Exception as e:  # one bad entry must never stop the whole run
                failed += 1
                if not isinstance(e, (discord.Forbidden, discord.NotFound)):
                    _log.warning("notify send: could not DM %s: %r", uid, e)
            await asyncio.sleep(2)
        await style.ok(ctx, f"Sent **{sent}**; **{failed}** couldn't be messaged (DMs closed or account gone)"
                       + (f"; {skipped} skipped (bots)." if skipped else "."))

    @commands.Cog.listener("on_message")
    async def notify_replies(self, message: discord.Message):
        if message.guild is not None or message.author.bot:
            return
        text = message.content.strip().lower().rstrip("!. ")
        if text in ("stop", "unsubscribe", "no"):
            await db.notify_remove_everywhere(message.author.id)
            try:
                await message.channel.send("🔕 Done — I won't message you about this again.")
            except discord.HTTPException:
                pass
            return
        if text in ("yes", "y", "yeah", "yep"):
            rows = await db.notify_pop_pending(message.author.id, time.time())
            if not rows:
                return
            try:
                await message.channel.send(f"Here you go: {rows[0]['invite']}\nYour old roles come back automatically once you join.")
            except discord.HTTPException:
                pass

    # ---------- auto backups ----------

    @tasks.loop(minutes=10)
    async def auto_backup_loop(self):
        try:
            rows = await db.list_auto_backup_guilds()
        except Exception:
            return
        now = time.time()
        for r in rows:
            if now - (r["last_auto"] or 0) < r["auto_hours"] * 3600:
                continue
            guild = self.bot.get_guild(r["guild_id"])
            if guild is None:
                continue
            try:
                await self._create_backup(guild, "auto", auto=True)
                await db.set_backup_settings(guild.id, last_auto=now)
            except Exception:
                _log.exception("auto backup failed for %s", guild.id)

    @auto_backup_loop.before_loop
    async def _before_auto(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(Vault(bot))
