"""
Server/message/voice statistics — a lighter, prefix-only take on what
Statbot (statbot.net) shows: per-member message/voice activity with
server-wide ranks, a lookback window (1d/7d/30d), top-channel/top-member
leaderboards, and a chart for a member's own activity.

Not included (statbot.net has these, but they need a lot more tracking
infrastructure than fits here): invite-attribution leaderboards, a
per-emoji usage leaderboard, and a custom/arbitrary date-range picker.

Commands: userstats (aliases ustats, su), serverstats (aliases sstats, st)
"""

import io
import time

import discord
from discord.ext import commands

from database import db

WINDOWS = ("1d", "7d", "30d")
WINDOW_DAYS = {"1d": 1, "7d": 7, "30d": 30}
ALL_TIME_DAYS = 36500  # effectively "since the beginning" for ranks/top-channel lookups

CATEGORIES = [
    "Overview",
    "Top Message Members",
    "Top Voice Members",
    "Top Message Channels",
    "Top Voice Channels",
]

LINE_MSG = (67, 181, 129)
LINE_VOICE = (237, 66, 155)
GRID_COLOR = (60, 63, 69)
TEXT_COLOR = (170, 174, 182)
BG_COLOR = (49, 51, 56)


def _day_n_ago(n: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - n * 86400))


def _today() -> str:
    return _day_n_ago(0)


def _fmt_hours(seconds: int) -> str:
    return f"{seconds / 3600:.2f}"


def render_activity_chart(days: list, msg_values: list, voice_hours: list) -> io.BytesIO:
    from PIL import Image, ImageDraw, ImageFont

    w, h = 760, 320
    pad_l, pad_r, pad_t, pad_b = 60, 60, 30, 40
    img = Image.new("RGB", (w, h), BG_COLOR)
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=13)
    except TypeError:
        font = ImageFont.load_default()

    plot_w, plot_h = w - pad_l - pad_r, h - pad_t - pad_b
    max_msg = max(max(msg_values, default=0), 1)
    max_voice = max(max(voice_hours, default=0), 1)
    n = len(days)

    def x_at(i):
        return pad_l + (plot_w * i / max(n - 1, 1))

    def y_for(v, maxv):
        return pad_t + plot_h - (plot_h * v / maxv)

    for frac in (0, 0.25, 0.5, 0.75, 1.0):
        y = pad_t + plot_h * (1 - frac)
        draw.line([(pad_l, y), (pad_l + plot_w, y)], fill=GRID_COLOR, width=1)
        draw.text((6, y - 6), str(int(max_msg * frac)), font=font, fill=LINE_MSG)
        draw.text((w - pad_r + 8, y - 6), f"{max_voice * frac:.1f}", font=font, fill=LINE_VOICE)

    step = max(1, n // 8)
    for i, d in enumerate(days):
        if i % step == 0 or i == n - 1:
            draw.text((x_at(i) - 14, h - pad_b + 8), d[5:], font=font, fill=TEXT_COLOR)

    msg_pts = [(x_at(i), y_for(v, max_msg)) for i, v in enumerate(msg_values)]
    voice_pts = [(x_at(i), y_for(v, max_voice)) for i, v in enumerate(voice_hours)]
    if len(msg_pts) > 1:
        draw.line(msg_pts, fill=LINE_MSG, width=3)
    if len(voice_pts) > 1:
        draw.line(voice_pts, fill=LINE_VOICE, width=3)

    # The default PIL bitmap font has no glyph for "●", so draw the legend
    # swatches as small rectangles instead of a unicode bullet character.
    draw.rectangle([pad_l, 8, pad_l + 8, 16], fill=LINE_MSG)
    draw.text((pad_l + 14, 6), "Messages", font=font, fill=LINE_MSG)
    draw.rectangle([pad_l + 100, 8, pad_l + 108, 16], fill=LINE_VOICE)
    draw.text((pad_l + 114, 6), "Voice Hours", font=font, fill=LINE_VOICE)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


class RangeButtons(discord.ui.View):
    """Shared 1d/7d/30d + refresh row, used by both stats views below."""

    def __init__(self, timeout: float = 180):
        super().__init__(timeout=timeout)
        self.window = "7d"
        self.message: discord.Message = None
        self._sync_button_styles()

    def _sync_button_styles(self):
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id in WINDOWS:
                item.style = (
                    discord.ButtonStyle.primary if item.custom_id == self.window
                    else discord.ButtonStyle.secondary
                )

    async def _set_window(self, interaction: discord.Interaction, window: str):
        self.window = window
        self._sync_button_styles()
        await self.refresh(interaction)

    @discord.ui.button(label="1d", style=discord.ButtonStyle.secondary, custom_id="1d", row=0)
    async def _w1(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_window(interaction, "1d")

    @discord.ui.button(label="7d", style=discord.ButtonStyle.primary, custom_id="7d", row=0)
    async def _w7(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_window(interaction, "7d")

    @discord.ui.button(label="30d", style=discord.ButtonStyle.secondary, custom_id="30d", row=0)
    async def _w30(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_window(interaction, "30d")

    @discord.ui.button(label="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def _refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.refresh(interaction)

    async def refresh(self, interaction: discord.Interaction):
        raise NotImplementedError

    async def on_timeout(self):
        if self.message:
            for item in self.children:
                item.disabled = True
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class UserStatsView(RangeButtons):
    def __init__(self, guild: discord.Guild, target: discord.abc.User):
        super().__init__()
        self.guild = guild
        self.target = target
        self.show_chart = False

    @discord.ui.button(label="📈 Chart", style=discord.ButtonStyle.secondary, row=1)
    async def _chart(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.show_chart = not self.show_chart
        button.style = discord.ButtonStyle.primary if self.show_chart else discord.ButtonStyle.secondary
        await self.refresh(interaction)

    async def build(self):
        guild, user = self.guild, self.target
        since_day = _day_n_ago(WINDOW_DAYS[self.window] - 1)
        all_time = _day_n_ago(ALL_TIME_DAYS)

        m1, m7, m30 = (
            await db.user_message_total(guild.id, user.id, _day_n_ago(0)),
            await db.user_message_total(guild.id, user.id, _day_n_ago(6)),
            await db.user_message_total(guild.id, user.id, _day_n_ago(29)),
        )
        v1, v7, v30 = (
            await db.user_voice_total(guild.id, user.id, _day_n_ago(0)),
            await db.user_voice_total(guild.id, user.id, _day_n_ago(6)),
            await db.user_voice_total(guild.id, user.id, _day_n_ago(29)),
        )
        msg_rank, _ = await db.rank_message_user(guild.id, user.id, all_time)
        voice_rank, _ = await db.rank_voice_user(guild.id, user.id, all_time)
        top_chan_msg = await db.user_top_channel(guild.id, user.id, all_time)
        top_chan_voice = await db.user_top_channel(guild.id, user.id, all_time, voice=True)

        embed = discord.Embed(color=discord.Color.blurple())
        embed.set_author(name=f"{user.display_name} — {guild.name}", icon_url=user.display_avatar.url)
        embed.add_field(name="Account Created", value=discord.utils.format_dt(user.created_at, "D"), inline=True)
        member = guild.get_member(user.id)
        if member and member.joined_at:
            embed.add_field(name="Joined On", value=discord.utils.format_dt(member.joined_at, "D"), inline=True)
        embed.add_field(
            name="Server Ranks",
            value=f"Message: **#{msg_rank or '—'}**\nVoice: **#{voice_rank or '—'}**",
            inline=False,
        )
        embed.add_field(name="Messages", value=f"1d: **{m1}**\n7d: **{m7}**\n30d: **{m30}**", inline=True)
        embed.add_field(
            name="Voice Activity",
            value=f"1d: **{_fmt_hours(v1)}h**\n7d: **{_fmt_hours(v7)}h**\n30d: **{_fmt_hours(v30)}h**",
            inline=True,
        )
        top_lines = []
        if top_chan_msg:
            top_lines.append(f"<#{top_chan_msg['channel_id']}> — {top_chan_msg['total']} messages")
        if top_chan_voice:
            top_lines.append(f"<#{top_chan_voice['channel_id']}> — {_fmt_hours(top_chan_voice['total'])}h voice")
        if top_lines:
            embed.add_field(name="Top Channels", value="\n".join(top_lines), inline=False)
        embed.set_footer(text=f"Window: {self.window} (chart only)" if self.show_chart else f"Window: {self.window}")

        file = None
        if self.show_chart:
            n_days = WINDOW_DAYS[self.window]
            days = [_day_n_ago(i) for i in range(n_days - 1, -1, -1)]
            msg_series, voice_series = await db.user_daily_series(guild.id, user.id, since_day)
            msg_values = [msg_series.get(d, 0) for d in days]
            voice_hours = [round(voice_series.get(d, 0) / 3600, 2) for d in days]
            buf = render_activity_chart(days, msg_values, voice_hours)
            file = discord.File(buf, filename="activity.png")
            embed.set_image(url="attachment://activity.png")
        return embed, file

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.defer()
        embed, file = await self.build()
        if file:
            await interaction.message.edit(embed=embed, attachments=[file], view=self)
        else:
            await interaction.message.edit(embed=embed, attachments=[], view=self)


class CategorySelect(discord.ui.Select):
    def __init__(self, parent: "ServerStatsView"):
        self.parent_view = parent
        options = [
            discord.SelectOption(label=c, default=(c == parent.category))
            for c in CATEGORIES
        ]
        super().__init__(placeholder="Make a selection", options=options, row=1)

    async def callback(self, interaction: discord.Interaction):
        self.parent_view.category = self.values[0]
        for opt in self.options:
            opt.default = opt.label == self.values[0]
        await self.parent_view.refresh(interaction)


class ServerStatsView(RangeButtons):
    def __init__(self, guild: discord.Guild):
        super().__init__()
        self.guild = guild
        self.category = "Overview"
        self.add_item(CategorySelect(self))

    async def build(self) -> discord.Embed:
        guild = self.guild
        since_day = _day_n_ago(WINDOW_DAYS[self.window] - 1)
        embed = discord.Embed(title=f"{guild.name} — {self.category}", color=discord.Color.blurple())

        if self.category == "Overview":
            lifetime_msg = await db.server_message_total(guild.id, _day_n_ago(ALL_TIME_DAYS))
            embed.add_field(name="Server Lookback", value=f"**{lifetime_msg}** messages (all-time)", inline=False)
            total_msg = await db.server_message_total(guild.id, since_day)
            total_voice = await db.server_voice_total(guild.id, since_day)
            embed.add_field(name="Messages", value=f"**{total_msg}**", inline=True)
            embed.add_field(name="Voice Activity", value=f"**{_fmt_hours(total_voice)}h**", inline=True)
            top_members = await db.top_message_members(guild.id, since_day, 3)
            top_channels = await db.top_message_channels(guild.id, since_day, 3)
            if top_members:
                embed.add_field(
                    name="Top Message Members",
                    value="\n".join(f"**{i}.** <@{r['user_id']}> — {r['total']}" for i, r in enumerate(top_members, 1)),
                    inline=False,
                )
            if top_channels:
                embed.add_field(
                    name="Top Message Channels",
                    value="\n".join(f"**{i}.** <#{r['channel_id']}> — {r['total']}" for i, r in enumerate(top_channels, 1)),
                    inline=False,
                )
        elif self.category == "Top Message Members":
            rows = await db.top_message_members(guild.id, since_day, 10)
            embed.description = "\n".join(
                f"**{i}.** <@{r['user_id']}> — {r['total']} messages" for i, r in enumerate(rows, 1)
            ) or "No data yet."
        elif self.category == "Top Voice Members":
            rows = await db.top_voice_members(guild.id, since_day, 10)
            embed.description = "\n".join(
                f"**{i}.** <@{r['user_id']}> — {_fmt_hours(r['total'])}h" for i, r in enumerate(rows, 1)
            ) or "No data yet."
        elif self.category == "Top Message Channels":
            rows = await db.top_message_channels(guild.id, since_day, 10)
            embed.description = "\n".join(
                f"**{i}.** <#{r['channel_id']}> — {r['total']} messages" for i, r in enumerate(rows, 1)
            ) or "No data yet."
        elif self.category == "Top Voice Channels":
            rows = await db.top_voice_channels(guild.id, since_day, 10)
            embed.description = "\n".join(
                f"**{i}.** <#{r['channel_id']}> — {_fmt_hours(r['total'])}h" for i, r in enumerate(rows, 1)
            ) or "No data yet."

        embed.set_footer(text=f"Server Lookback: last {WINDOW_DAYS[self.window]} day(s)")
        return embed

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.defer()
        embed = await self.build()
        await interaction.message.edit(embed=embed, view=self)


class Stats(commands.Cog):
    """Tracks message/voice activity and exposes it via ,userstats / ,serverstats."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (guild_id, user_id) -> (channel_id, join_timestamp)
        self._voice_sessions: dict = {}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        await db.bump_message_stat(message.guild.id, message.author.id, message.channel.id, _today())

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.bot:
            return
        key = (member.guild.id, member.id)
        now = time.time()

        if before.channel and (after.channel is None or after.channel.id != before.channel.id):
            session = self._voice_sessions.pop(key, None)
            if session:
                channel_id, start_ts = session
                elapsed = int(now - start_ts)
                if elapsed > 0:
                    await db.add_voice_seconds(member.guild.id, member.id, channel_id, _today(), elapsed)

        if after.channel and (before.channel is None or before.channel.id != after.channel.id):
            self._voice_sessions[key] = (after.channel.id, now)

    @commands.command(name="userstats", aliases=["ustats", "su", "u"])
    async def userstats(self, ctx: commands.Context, member: discord.Member = None):
        """Show a member's message/voice activity stats — ranks, lookback
        windows, top channels, and an optional activity chart."""
        target = member or ctx.author
        view = UserStatsView(ctx.guild, target)
        embed, file = await view.build()
        view.message = await ctx.send(embed=embed, file=file, view=view) if file else await ctx.send(embed=embed, view=view)

    @commands.command(name="serverstats", aliases=["sstats", "st", "t", "m", "sm"])
    async def serverstats(self, ctx: commands.Context):
        """Show server-wide message/voice leaderboards — pick a category
        from the dropdown and a lookback window with the buttons."""
        view = ServerStatsView(ctx.guild)
        embed = await view.build()
        view.message = await ctx.send(embed=embed, view=view)


async def setup(bot: commands.Bot):
    await bot.add_cog(Stats(bot))
