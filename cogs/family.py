"""
Family / relationship system.

Commands: marry, divorce, adopt, runaway, family
"""

import io

import discord
from discord.ext import commands

from cogs import style
from database import db

MAX_CHILDREN = 10
AVATAR_SIZE = 90
NODE_GAP = 150
ROW_GAP = 180
MARGIN_X, MARGIN_Y = 70, 70

LINE_COLOR = (88, 92, 102, 255)
BG_COLOR = (49, 51, 56, 255)
NAME_COLOR = (235, 235, 240, 255)
YOU_COLOR = (114, 137, 218, 255)
TAG_BG = (40, 42, 48, 255)
TAG_FG = (170, 174, 182, 255)


def _no_pings() -> discord.AllowedMentions:
    return discord.AllowedMentions.none()


async def _node_info(bot, user_id: int):
    """Returns (display_name, avatar_bytes_or_None) for a user ID, falling
    back gracefully if the account can no longer be fetched (left, deleted)."""
    user = bot.get_user(user_id)
    if user is None:
        try:
            user = await bot.fetch_user(user_id)
        except Exception:
            # Left Discord entirely, fetch failed, whatever — this is a
            # cosmetic image, so fall back to a placeholder rather than
            # letting one bad account break the whole tree.
            user = None
    if user is None:
        return f"Unknown ({user_id})", None
    try:
        avatar_bytes = await user.display_avatar.with_size(128).read()
    except Exception:
        avatar_bytes = None
    return user.display_name, avatar_bytes


def _circle_avatar(data, size):
    from PIL import Image, ImageDraw
    if data:
        try:
            im = Image.open(io.BytesIO(data)).convert("RGBA").resize((size, size))
        except Exception:
            im = Image.new("RGBA", (size, size), (60, 63, 69, 255))
    else:
        im = Image.new("RGBA", (size, size), (60, 63, 69, 255))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    im.putalpha(mask)
    return im


async def render_family_tree(bot, viewer_id: int) -> io.BytesIO:
    """Builds the family-tree image for a user: parents (+ their spouse) on
    top, siblings + self (+ spouse) in the middle, self's own children on
    the bottom — matching whichever rows actually apply."""
    from PIL import Image, ImageDraw, ImageFont

    parent_id = await db.get_parent(viewer_id)
    spouse_id = await db.get_spouse(viewer_id)
    children_ids = await db.get_children(viewer_id)

    async def mk(uid, tag, highlight=False, label=None):
        name, avatar = await _node_info(bot, uid)
        if label:
            name = label
        elif len(name) > 14:
            name = name[:13] + "…"
        return {"name": name, "avatar": avatar, "tag": tag, "highlight": highlight}

    rows = []
    spouse_index = None

    if parent_id:
        parent_spouse_id = await db.get_spouse(parent_id)
        row0 = [await mk(parent_id, "PARENT")]
        if parent_spouse_id:
            row0.append(await mk(parent_spouse_id, "PARENT"))
        rows.append(row0)

        sibling_ids = set(await db.get_children(parent_id))
        if parent_spouse_id:
            sibling_ids |= set(await db.get_children(parent_spouse_id))
        sibling_ids.discard(viewer_id)

        self_row = [await mk(sid, "SIBLING") for sid in sorted(sibling_ids)]
        self_index = len(self_row)
        self_row.append(await mk(viewer_id, None, highlight=True, label="You"))
        if spouse_id:
            spouse_index = len(self_row)
            self_row.append(await mk(spouse_id, "SPOUSE"))
        rows.append(self_row)
        self_row_i = 1
    else:
        self_row = [await mk(viewer_id, None, highlight=True, label="You")]
        self_index = 0
        if spouse_id:
            spouse_index = len(self_row)
            self_row.append(await mk(spouse_id, "SPOUSE"))
        rows.append(self_row)
        self_row_i = 0

    children_row_i = None
    if children_ids:
        rows.append([await mk(cid, "CHILD") for cid in children_ids])
        children_row_i = len(rows) - 1

    # ---- layout ----
    max_count = max(len(r) for r in rows)
    canvas_w = max(560, MARGIN_X * 2 + (max_count - 1) * NODE_GAP + AVATAR_SIZE)
    canvas_h = MARGIN_Y * 2 + (len(rows) - 1) * ROW_GAP + AVATAR_SIZE + 44

    img = Image.new("RGBA", (canvas_w, canvas_h), BG_COLOR)
    draw = ImageDraw.Draw(img)

    try:
        font_name = ImageFont.load_default(size=20)
        font_tag = ImageFont.load_default(size=14)
    except TypeError:
        font_name = font_tag = ImageFont.load_default()

    row_xs, row_y = [], []
    for i, row in enumerate(rows):
        y = MARGIN_Y + i * ROW_GAP + AVATAR_SIZE // 2
        n = len(row)
        total_w = (n - 1) * NODE_GAP
        start_x = canvas_w // 2 - total_w // 2
        row_xs.append([start_x + j * NODE_GAP for j in range(n)])
        row_y.append(y)

    dot_r = 6

    def connector_pair(xs, y):
        if len(xs) == 2:
            draw.line([(xs[0], y), (xs[1], y)], fill=LINE_COLOR, width=3)
            mx = (xs[0] + xs[1]) // 2
            draw.ellipse([mx - dot_r, y - dot_r, mx + dot_r, y + dot_r], fill=LINE_COLOR)
            return mx, y
        return xs[0], y

    def connector_fan(origin_x, origin_y, target_xs, target_y):
        if not target_xs:
            return
        # Bias the bus line two-thirds of the way down, past the origin
        # row's name/tag text, instead of a flat midpoint.
        bus_y = origin_y + int((target_y - origin_y) * 0.65)
        draw.line([(origin_x, origin_y), (origin_x, bus_y)], fill=LINE_COLOR, width=3)
        lo, hi = min(target_xs), max(target_xs)
        if lo != hi:
            draw.line([(lo, bus_y), (hi, bus_y)], fill=LINE_COLOR, width=3)
        for tx in target_xs:
            draw.line([(tx, bus_y), (tx, target_y)], fill=LINE_COLOR, width=3)

    # Connectors are drawn before the avatars so the lines tuck under them.
    if parent_id:
        origin_x, origin_y = connector_pair(row_xs[0], row_y[0])
        connector_fan(origin_x, origin_y, row_xs[1], row_y[1])

    self_x = row_xs[self_row_i][self_index]
    bus_origin_x = self_x
    if spouse_index is not None:
        spouse_x = row_xs[self_row_i][spouse_index]
        y = row_y[self_row_i]
        draw.line([(self_x, y), (spouse_x, y)], fill=LINE_COLOR, width=3)
        bus_origin_x = (self_x + spouse_x) // 2
        draw.ellipse(
            [bus_origin_x - dot_r, y - dot_r, bus_origin_x + dot_r, y + dot_r],
            fill=LINE_COLOR,
        )

    if children_row_i is not None:
        connector_fan(bus_origin_x, row_y[self_row_i], row_xs[children_row_i], row_y[children_row_i])

    def draw_node(node, x, y):
        avatar_img = _circle_avatar(node["avatar"], AVATAR_SIZE)
        img.paste(avatar_img, (x - AVATAR_SIZE // 2, y - AVATAR_SIZE // 2), avatar_img)
        if node["highlight"]:
            r = AVATAR_SIZE // 2 + 4
            draw.ellipse([x - r, y - r, x + r, y + r], outline=YOU_COLOR, width=4)
        label = node["name"]
        color = YOU_COLOR if node["highlight"] else NAME_COLOR
        tw = draw.textlength(label, font=font_name)
        label_y = y + AVATAR_SIZE // 2 + 8
        draw.text((x - tw / 2, label_y), label, font=font_name, fill=color)
        if node["tag"]:
            tagw = draw.textlength(node["tag"], font=font_tag)
            tag_y = label_y + 24
            pad = 6
            draw.rounded_rectangle(
                [x - tagw / 2 - pad, tag_y, x + tagw / 2 + pad, tag_y + 20],
                radius=8, fill=TAG_BG,
            )
            draw.text((x - tagw / 2, tag_y + 2), node["tag"], font=font_tag, fill=TAG_FG)

    for i, row in enumerate(rows):
        for j, node in enumerate(row):
            draw_node(node, row_xs[i][j], row_y[i])

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf


class ConfirmView(discord.ui.View):
    """A plain Yes/Cancel confirmation, usable for any of the family
    commands below — only the person being asked can press a button."""

    def __init__(self, asked_id: int, yes_label: str, timeout: float = 60):
        super().__init__(timeout=timeout)
        self.asked_id = asked_id
        self.result: bool | None = None
        self.message: discord.Message | None = None
        self.children[0].label = yes_label

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.asked_id:
            await interaction.response.send_message("This isn't for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.result = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.result = False
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()

    async def on_timeout(self):
        if self.message:
            for item in self.children:
                item.disabled = True
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class Family(commands.Cog):
    """Marry, adopt, and build out a little Discord family tree."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _confirm(self, ctx: commands.Context, target: discord.User, text: str, yes_label: str) -> bool:
        view = ConfirmView(target.id, yes_label)
        embed = discord.Embed(description=text, color=style.COLOR_WARN)
        view.message = await ctx.send(embed=embed, view=view, allowed_mentions=_no_pings())
        await view.wait()
        return bool(view.result)

    # ---------------- marry / divorce ----------------

    @commands.command(name="marry")
    async def marry(self, ctx: commands.Context, member: discord.Member = None):
        """Propose marriage to another member."""
        if member is None:
            return await style.err(ctx, "Who do you want to marry? `,marry @user`")
        if member.id == ctx.author.id:
            return await style.err(ctx, "You can't marry yourself.")
        if member.bot:
            return await style.err(ctx, "You can't marry a bot.")

        if await db.get_spouse(ctx.author.id) is not None:
            return await style.err(ctx, "You're already married — `,divorce` first.")
        if await db.get_spouse(member.id) is not None:
            return await style.err(ctx, f"**{member.display_name}** is already married to someone else.")

        accepted = await self._confirm(
            ctx, member,
            f"💍 {member.mention}, {ctx.author.mention} wants to marry you. Do you accept?",
            "Accept",
        )
        if not accepted:
            return await style.send(ctx, "The proposal was turned down.", style.COLOR_WARN)

        # Re-check in case either side married someone else while this was open.
        if await db.get_spouse(ctx.author.id) is not None or await db.get_spouse(member.id) is not None:
            return await style.err(ctx, "One of you got married to someone else in the meantime.")

        await db.create_marriage(ctx.author.id, member.id)
        await style.ok(ctx, f"💍 {ctx.author.mention} and {member.mention} are now married!")

    @commands.command(name="divorce")
    async def divorce(self, ctx: commands.Context):
        """End your current marriage."""
        spouse_id = await db.get_spouse(ctx.author.id)
        if spouse_id is None:
            return await style.err(ctx, "You're not married to anyone.")

        name, _ = await _node_info(self.bot, spouse_id)
        view = ConfirmView(ctx.author.id, "Divorce")
        embed = discord.Embed(
            description=f"⚠️ Are you sure you want to divorce **{name}**?",
            color=style.COLOR_WARN,
        )
        view.message = await ctx.send(embed=embed, view=view, allowed_mentions=_no_pings())
        await view.wait()
        if not view.result:
            return

        await db.remove_marriage(ctx.author.id)
        await style.ok(ctx, f"💔 You're no longer married to **{name}**.")

    # ---------------- adopt / runaway ----------------

    @commands.command(name="adopt")
    async def adopt(self, ctx: commands.Context, member: discord.Member = None):
        """Adopt another member into your family (max 10 children)."""
        if member is None:
            return await style.err(ctx, "Who do you want to adopt? `,adopt @user`")
        if member.id == ctx.author.id:
            return await style.err(ctx, "You can't adopt yourself.")
        if member.bot:
            return await style.err(ctx, "You can't adopt a bot.")

        if await db.get_parent(member.id) is not None:
            return await style.err(ctx, f"**{member.display_name}** already has a parent.")
        if await db.get_parent(ctx.author.id) == member.id or await db.get_parent(member.id) == ctx.author.id:
            return await style.err(ctx, "You can't adopt your own parent or child.")
        if await db.get_spouse(ctx.author.id) == member.id:
            return await style.err(ctx, "You can't adopt your spouse.")

        existing = await db.count_children(ctx.author.id)
        if existing >= MAX_CHILDREN:
            return await style.err(ctx, f"You already have {MAX_CHILDREN} children — that's the max.")

        accepted = await self._confirm(
            ctx, member,
            f"👪 {member.mention}, {ctx.author.mention} wants to adopt you into their family. Do you accept?",
            "Accept",
        )
        if not accepted:
            return await style.send(ctx, "The adoption offer was turned down.", style.COLOR_WARN)

        if await db.get_parent(member.id) is not None:
            return await style.err(ctx, f"**{member.display_name}** already has a parent now.")
        if await db.count_children(ctx.author.id) >= MAX_CHILDREN:
            return await style.err(ctx, f"You already have {MAX_CHILDREN} children — that's the max.")

        await db.create_adoption(ctx.author.id, member.id)
        await style.ok(ctx, f"👪 {ctx.author.mention} adopted {member.mention} into their family!")

    @commands.command(name="runaway")
    async def runaway(self, ctx: commands.Context, member: discord.Member = None):
        """Leave your parent's family. Runs away from your actual parent
        automatically — a target only matters if you want to double-check
        who that is."""
        actual_parent_id = await db.get_parent(ctx.author.id)
        if actual_parent_id is None:
            return await style.err(ctx, "You don't have a parent to run away from.")
        if member is not None and member.id != actual_parent_id:
            return await style.err(ctx, f"**{member.display_name}** isn't your parent.")

        parent_name, _ = await _node_info(self.bot, actual_parent_id)
        accepted = await self._confirm(
            ctx, ctx.author,
            f"⚠️ {ctx.author.mention}: Are you sure you want to run away from **{parent_name}**?",
            "Run Away",
        )
        if not accepted:
            return

        await db.remove_adoption(actual_parent_id, ctx.author.id)
        await style.ok(ctx, f"🏃 {ctx.author.mention} ran away from **{parent_name}**'s family.")

    # ---------------- family tree ----------------

    @commands.command(name="family")
    async def family(self, ctx: commands.Context, member: discord.Member = None):
        """Show a member's family tree (parents, spouse, siblings, children)."""
        target = member or ctx.author
        parent_id = await db.get_parent(target.id)
        spouse_id = await db.get_spouse(target.id)
        children_ids = await db.get_children(target.id)
        if not parent_id and not spouse_id and not children_ids:
            whose = "You don't" if target.id == ctx.author.id else f"**{target.display_name}** doesn't"
            return await style.err(ctx, f"{whose} have any family set up yet.")

        async with ctx.typing():
            buf = await render_family_tree(self.bot, target.id)
        file = discord.File(buf, filename="family.png")
        embed = discord.Embed(title=target.display_name, color=style.COLOR_OK)
        embed.set_image(url="attachment://family.png")
        await ctx.send(embed=embed, file=file, allowed_mentions=_no_pings())


async def setup(bot: commands.Bot):
    await bot.add_cog(Family(bot))
