"""
Native Discord AutoMod management, keyless RSS feeds (YouTube / Reddit) and
roleplay interaction commands. All commands are prefix-only.
"""

import random
import re
import xml.etree.ElementTree as ET
from typing import Optional

import aiohttp
import discord
from discord.ext import commands, tasks

from database import db
from cogs import style

COLOR = 0x2B2D31
ATOM = "{http://www.w3.org/2005/Atom}"
UA = {"User-Agent": "Mozilla/5.0 (compatible; latenight-bot/1.0)"}


# =====================================================================
# Native AutoMod
# =====================================================================

class AutoModNative(commands.Cog):
    """Create and manage Discord's built-in AutoMod rules."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        return ctx.guild is not None

    @staticmethod
    def _block_actions():
        return [discord.AutoModRuleAction(custom_message="Blocked by AutoMod.")]

    async def _create(self, ctx, name, trigger, timeout_minutes: int = 0):
        actions = self._block_actions()
        if timeout_minutes:
            import datetime
            actions.append(discord.AutoModRuleAction(duration=datetime.timedelta(minutes=timeout_minutes)))
        try:
            rule = await ctx.guild.create_automod_rule(
                name=name[:100], event_type=discord.AutoModRuleEventType.message_send,
                trigger=trigger, actions=actions, enabled=True, reason=f"{ctx.author}: automod",
            )
        except discord.HTTPException as e:
            return await style.err(ctx, f"Discord refused: {e}")
        await style.ok(ctx, f"Created AutoMod rule **{rule.name}** (`{rule.id}`).")

    @commands.group(name="automod", invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def automod(self, ctx: commands.Context):
        """Native AutoMod: list, keyword, regex, mentions, spam, invites, log, edit, remove."""
        await ctx.invoke(self.automod_list)

    @automod.command(name="list", aliases=["config"])
    async def automod_list(self, ctx: commands.Context):
        try:
            rules = await ctx.guild.fetch_automod_rules()
        except discord.HTTPException as e:
            return await style.err(ctx, f"Couldn't load rules: {e}")
        if not rules:
            return await ctx.send("No AutoMod rules yet. Try `automod keyword <name> word1, word2`.")
        lines = [f"{'🟢' if r.enabled else '🔴'} `{r.id}` **{r.name}** — {r.trigger.type.name}" for r in rules]
        await ctx.send(embed=discord.Embed(title="AutoMod rules", description="\n".join(lines)[:4000], color=COLOR))

    @automod.command(name="keyword", aliases=["words"])
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_keyword(self, ctx: commands.Context, name: str, *, words: str):
        """automod keyword <rule name> word1, word2, *wild*"""
        kws = [w.strip() for w in words.split(",") if w.strip()][:1000]
        if not kws:
            return await ctx.send("Give at least one word.")
        await self._create(ctx, name, discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=kws))

    @automod.command(name="regex")
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_regex(self, ctx: commands.Context, name: str, *, pattern: str):
        """automod regex <rule name> <pattern>"""
        try:
            re.compile(pattern)
        except re.error as e:
            return await ctx.send(f"Invalid regex: {e}")
        await self._create(ctx, name, discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, regex_patterns=[pattern]))

    @automod.command(name="mentions")
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_mentions(self, ctx: commands.Context, limit: commands.Range[int, 1, 50] = 5):
        """Block messages with more than N unique mentions."""
        await self._create(
            ctx, "Mention spam",
            discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.mention_spam, mention_limit=limit),
        )

    @automod.command(name="spam")
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_spam(self, ctx: commands.Context):
        """Enable Discord's built-in spam detection."""
        await self._create(ctx, "Spam", discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.spam))

    @automod.command(name="invites")
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_invites(self, ctx: commands.Context):
        """Block Discord invite links."""
        await self._create(
            ctx, "Invite links",
            discord.AutoModTrigger(
                type=discord.AutoModRuleTriggerType.keyword,
                regex_patterns=[r"(?:discord(?:app)?\.com/invite|discord\.gg)/\w+"],
            ),
        )

    async def _find(self, ctx, rule_id: int):
        try:
            return await ctx.guild.fetch_automod_rule(rule_id)
        except discord.HTTPException:
            await ctx.send("Rule not found.")
            return None

    @automod.command(name="edit")
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_edit(self, ctx: commands.Context, rule_id: int, setting: str, *, value: str = ""):
        """automod edit <id> enable|disable|name <new name>|words <a, b>"""
        rule = await self._find(ctx, rule_id)
        if not rule:
            return
        s = setting.lower()
        try:
            if s in ("enable", "on"):
                await rule.edit(enabled=True)
            elif s in ("disable", "off"):
                await rule.edit(enabled=False)
            elif s == "name" and value:
                await rule.edit(name=value[:100])
            elif s in ("words", "keywords") and value:
                kws = [w.strip() for w in value.split(",") if w.strip()]
                await rule.edit(trigger=discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=kws))
            else:
                return await ctx.send("Use: `enable`, `disable`, `name <text>`, or `words <a, b>`.")
        except discord.HTTPException as e:
            return await style.err(ctx, f"Discord refused: {e}")
        await style.ok(ctx, "Rule updated.")

    @automod.command(name="log")
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_log(self, ctx: commands.Context, channel: discord.TextChannel):
        """Send an alert to a channel whenever any AutoMod rule triggers."""
        done = 0
        for rule in await ctx.guild.fetch_automod_rules():
            actions = [a for a in rule.actions if a.type is not discord.AutoModRuleActionType.send_alert_message]
            actions.append(discord.AutoModRuleAction(channel_id=channel.id))
            try:
                await rule.edit(actions=actions)
                done += 1
            except discord.HTTPException:
                pass
        await style.ok(ctx, f"Alerts for **{done}** rule(s) will go to {channel.mention}.")

    @automod.command(name="remove", aliases=["delete"])
    @commands.bot_has_permissions(manage_guild=True)
    async def automod_remove(self, ctx: commands.Context, rule_id: int):
        rule = await self._find(ctx, rule_id)
        if not rule:
            return
        await rule.delete(reason=f"{ctx.author}: automod remove")
        await ctx.send("🗑️ Rule removed.")


# =====================================================================
# RSS feeds (no API keys)
# =====================================================================

YT_ID_RE = re.compile(r"UC[\w-]{22}")


class Feeds(commands.Cog):
    """Post new YouTube uploads and subreddit posts to a channel."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.poll.start()

    def cog_unload(self):
        self.poll.cancel()

    async def cog_check(self, ctx: commands.Context) -> bool:
        return ctx.guild is not None

    async def _get(self, url: str) -> Optional[str]:
        try:
            async with aiohttp.ClientSession(headers=UA, timeout=aiohttp.ClientTimeout(total=15)) as s:
                async with s.get(url) as r:
                    return await r.text() if r.status == 200 else None
        except (aiohttp.ClientError, TimeoutError):
            return None

    async def _youtube_channel_id(self, ref: str) -> Optional[str]:
        m = YT_ID_RE.search(ref)
        if m:
            return m.group(0)
        if not ref.startswith("http"):
            ref = f"https://www.youtube.com/{ref if ref.startswith('@') else '@' + ref}"
        html = await self._get(ref)
        if not html:
            return None
        m = re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', html) or re.search(r"channel_id=(UC[\w-]{22})", html)
        return m.group(1) if m else None

    @staticmethod
    def parse_entries(xml_text: str) -> list[dict]:
        """Parse an Atom feed into [{id, title, link, author}] newest-first."""
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        out = []
        for e in root.findall(f"{ATOM}entry"):
            link = e.find(f"{ATOM}link")
            out.append({
                "id": (e.findtext(f"{ATOM}id") or "").strip(),
                "title": (e.findtext(f"{ATOM}title") or "").strip(),
                "link": link.get("href") if link is not None else "",
                "author": (e.findtext(f"{ATOM}author/{ATOM}name") or "").strip(),
            })
        return out

    @commands.group(name="feed", aliases=["feeds"], invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def feed(self, ctx: commands.Context):
        """Feeds: feed youtube <#channel> <channel url|@handle>, feed reddit <#channel> <subreddit>, feed list, feed remove <id>"""
        await ctx.invoke(self.feed_list)

    @feed.command(name="youtube", aliases=["yt"])
    async def feed_youtube(self, ctx: commands.Context, channel: discord.TextChannel, *, ref: str):
        async with ctx.typing():
            cid = await self._youtube_channel_id(ref.strip())
        if not cid:
            return await ctx.send("Couldn't find that YouTube channel. Use its URL, @handle or channel ID (UC…).")
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
        if not await db.feed_add(ctx.guild.id, channel.id, "youtube", url):
            return await ctx.send("That feed already exists in that channel.")
        await style.ok(ctx, f"New uploads from `{cid}` will be posted in {channel.mention}.")

    @feed.command(name="reddit")
    async def feed_reddit(self, ctx: commands.Context, channel: discord.TextChannel, subreddit: str):
        sub = re.sub(r"^(?:https?://(?:www\.)?reddit\.com)?/?r/", "", subreddit.strip()).strip("/")
        if not re.fullmatch(r"\w{2,21}", sub):
            return await ctx.send("That doesn't look like a subreddit name.")
        url = f"https://www.reddit.com/r/{sub}/new/.rss"
        if not await db.feed_add(ctx.guild.id, channel.id, "reddit", url):
            return await ctx.send("That feed already exists in that channel.")
        await style.ok(ctx, f"New posts from **r/{sub}** will be posted in {channel.mention}.")

    @feed.command(name="list")
    async def feed_list(self, ctx: commands.Context):
        rows = await db.feed_list(ctx.guild.id)
        if not rows:
            return await ctx.send("No feeds set up.")
        await ctx.send("\n".join(f"`{r['id']}` {r['kind']} → <#{r['channel_id']}> — {r['url']}" for r in rows)[:1900])

    @feed.command(name="remove", aliases=["delete"])
    async def feed_remove(self, ctx: commands.Context, feed_id: int):
        await ctx.send("🗑️ Removed." if await db.feed_remove(ctx.guild.id, feed_id) else "No such feed.")

    @tasks.loop(minutes=5)
    async def poll(self):
        for row in await db.feed_list():
            try:
                await self._poll_one(row)
            except Exception as e:
                print(f"[feeds] {row['url']}: {e!r}")

    @poll.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    async def _poll_one(self, row):
        text = await self._get(row["url"])
        if not text:
            return
        entries = self.parse_entries(text)
        if not entries:
            return
        ids = [e["id"] for e in entries]
        if row["last_id"] is None:  # first run: just remember where we are
            await db.feed_set_last(row["id"], ids[0])
            return
        if row["last_id"] not in ids:
            fresh = entries[:1]
        else:
            fresh = entries[: ids.index(row["last_id"])]
        if not fresh:
            return
        channel = self.bot.get_channel(row["channel_id"])
        if channel is None:
            return
        for e in reversed(fresh[:5]):
            try:
                if row["kind"] == "youtube":
                    await channel.send(f"📺 **{e['author']}** uploaded: {e['link']}")
                else:
                    embed = discord.Embed(title=e["title"][:256], url=e["link"], color=0xFF4500)
                    embed.set_footer(text=f"Reddit • {e['author']}")
                    await channel.send(embed=embed)
            except discord.HTTPException:
                pass
        await db.feed_set_last(row["id"], ids[0])


# =====================================================================
# Roleplay interactions
# =====================================================================

# name: (text with {a} actor and {b} target, nekos.best endpoint or None)
ROLEPLAY = {
    "hug": ("{a} hugs {b}", "hug"),
    "kiss": ("{a} kisses {b}", "kiss"),
    "pat": ("{a} pats {b}", "pat"),
    "slap": ("{a} slaps {b}", "slap"),
    "cuddle": ("{a} cuddles {b}", "cuddle"),
    "poke": ("{a} pokes {b}", "poke"),
    "bite": ("{a} bites {b}", "bite"),
    "highfive": ("{a} high-fives {b}", "highfive"),
    "wave": ("{a} waves at {b}", "wave"),
    "tickle": ("{a} tickles {b}", "tickle"),
    "punch": ("{a} punches {b}", "punch"),
    "bonk": ("{a} bonks {b}", "bonk"),
    "yeet": ("{a} yeets {b}", "yeet"),
    "wink": ("{a} winks at {b}", "wink"),
    "cry": ("{a} cries", "cry"),
    "blush": ("{a} blushes", "blush"),
    "dance": ("{a} dances", "dance"),
    "laugh": ("{a} laughs", "laugh"),
    "smile": ("{a} smiles", "smile"),
    "stare": ("{a} stares at {b}", "stare"),
    "handhold": ("{a} holds hands with {b}", "handhold"),
    "feed": ("{a} feeds {b}", "feed"),
    "shoot": ("{a} shoots {b}", "shoot"),
    "facepalm": ("{a} facepalms", "facepalm"),
}


def _rp_command(name: str, template: str, endpoint: str):
    async def callback(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        text = template.format(a=f"**{ctx.author.display_name}**", b=f"**{member.display_name}**" if member else "**themselves**")
        embed = discord.Embed(description=text, color=COLOR)
        gif = await self._gif(endpoint)
        if gif:
            embed.set_image(url=gif)
            embed.set_footer(text="via nekos.best")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    callback.__qualname__ = f"Roleplay.{name}"  # discord.py must see this as a method
    callback.__doc__ = f"Roleplay: {template.format(a='you', b='someone')}."
    return commands.command(name=name)(callback)


class Roleplay(commands.Cog):
    """Interaction commands such as hug, pat and slap."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        return ctx.guild is not None

    async def _gif(self, endpoint: str) -> Optional[str]:
        try:
            async with aiohttp.ClientSession(headers=UA, timeout=aiohttp.ClientTimeout(total=6)) as s:
                async with s.get(f"https://nekos.best/api/v2/{endpoint}") as r:
                    if r.status != 200:
                        return None
                    data = await r.json()
                    return random.choice(data["results"])["url"]
        except (aiohttp.ClientError, TimeoutError, KeyError, ValueError, IndexError):
            return None

    hug = _rp_command("hug", *ROLEPLAY["hug"])
    kiss = _rp_command("kiss", *ROLEPLAY["kiss"])
    pat = _rp_command("pat", *ROLEPLAY["pat"])
    slap = _rp_command("slap", *ROLEPLAY["slap"])
    cuddle = _rp_command("cuddle", *ROLEPLAY["cuddle"])
    poke = _rp_command("poke", *ROLEPLAY["poke"])
    bite = _rp_command("bite", *ROLEPLAY["bite"])
    highfive = _rp_command("highfive", *ROLEPLAY["highfive"])
    wave = _rp_command("wave", *ROLEPLAY["wave"])
    tickle = _rp_command("tickle", *ROLEPLAY["tickle"])
    punch = _rp_command("punch", *ROLEPLAY["punch"])
    bonk = _rp_command("bonk", *ROLEPLAY["bonk"])
    yeet = _rp_command("yeet", *ROLEPLAY["yeet"])
    wink = _rp_command("wink", *ROLEPLAY["wink"])
    cry = _rp_command("cry", *ROLEPLAY["cry"])
    blush = _rp_command("blush", *ROLEPLAY["blush"])
    dance = _rp_command("dance", *ROLEPLAY["dance"])
    laugh = _rp_command("laugh", *ROLEPLAY["laugh"])
    smile = _rp_command("smile", *ROLEPLAY["smile"])
    stare = _rp_command("stare", *ROLEPLAY["stare"])
    handhold = _rp_command("handhold", *ROLEPLAY["handhold"])
    feed_ = _rp_command("feedrp", *ROLEPLAY["feed"])
    shoot = _rp_command("shoot", *ROLEPLAY["shoot"])
    facepalm = _rp_command("facepalm", *ROLEPLAY["facepalm"])


async def setup(bot: commands.Bot):
    await bot.add_cog(AutoModNative(bot))
    await bot.add_cog(Feeds(bot))
    await bot.add_cog(Roleplay(bot))
