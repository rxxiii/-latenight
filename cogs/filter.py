import datetime
import os
import re
import time
import unicodedata
import urllib.parse
import base64
import asyncio
import aiohttp
from collections import defaultdict, deque

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database import db

# Matches discord.gg, discord.com/invite, discordapp.com/invite, and the
# dsc.gg shortlink domain. We strip ALL whitespace from the message before
# testing against this, so "discord . gg / abc" still gets caught.
INVITE_PATTERN = re.compile(
    r"(discord\.gg|discord(?:app)?\.com/invite|dsc\.gg)/?[a-zA-Z0-9\-]+",
    re.IGNORECASE,
)

LEET_MAP = str.maketrans({
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b",
    "@": "a", "$": "s", "!": "i",
})

# Common cross-alphabet lookalikes ("homoglyphs") that render nearly
# identical to Latin letters but are different characters, so plain
# lowercasing doesn't catch them — mainly Cyrillic and a few Greek letters.
HOMOGLYPH_MAP = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ѕ": "s", "ԁ": "d", "ո": "n", "ϲ": "c", "ⅰ": "i", "ⅼ": "l",
    "α": "a", "ο": "o", "ρ": "p", "ѵ": "v", "ᴀ": "a", "ʙ": "b",
})

NON_LETTER = re.compile(r"[^a-z]")
NON_LETTER_KEEP_SPACE_STAR = re.compile(r"[^a-z\s*]")
NON_LETTER_KEEP_SPACE = re.compile(r"[^a-z\s]")
ZERO_WIDTH = re.compile(r"[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\u2800\u3000\ufeff]")
REPEATED_LETTER = re.compile(r"(.)\1{2,}")
WHITESPACE = re.compile(r"\s+")

# Characters commonly used to visually separate letters without adding a
# normal space. They are removed before matching so e.g. f\u200b.u\200b.c\u200b.k
# is treated like "fuck".
INVISIBLE_CHARS = set("\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180e\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2066\u2067\u2068\u2069\u206a\u206b\u206c\u206d\u206e\u206f\u2800\ufeff")

# How many extra alphabetic characters a filtered word may contain while
# still being considered an obfuscated form. This catches forms such as
# "badxx", "xxbad", and "baxd" without treating every long word containing
# a short blocked word as a match.
MAX_INSERTED_LETTERS = 2


def _clean(text: str, keep_stars: bool = False) -> str:
    """Aggressive Unicode/obfuscation normalization used by the filter."""
    text = ZERO_WIDTH.sub("", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().translate(HOMOGLYPH_MAP).translate(LEET_MAP)
    text = (NON_LETTER_KEEP_SPACE_STAR if keep_stars else NON_LETTER_KEEP_SPACE).sub("", text)
    text = REPEATED_LETTER.sub(r"\1", text)
    return WHITESPACE.sub(" ", text).strip()


def _compact(text: str) -> str:
    """Return only normalized ASCII letters."""
    return NON_LETTER.sub("", _clean(text)).lower()


def _is_subsequence(needle: str, haystack: str) -> bool:
    """Whether needle appears in order inside haystack."""
    if not needle:
        return False
    i = 0
    for ch in haystack:
        if i < len(needle) and ch == needle[i]:
            i += 1
            if i == len(needle):
                return True
    return False


def _within_insert_tolerance(token: str, word: str) -> bool:
    """Catch a filtered word with a small number of inserted letters.

    This is intentionally length-bounded to reduce false positives. It does
    not use a broad fuzzy ratio because that would make short words match
    unrelated normal words too easily.
    """
    if not token or not word:
        return False
    if len(token) <= len(word) or len(token) > len(word) + MAX_INSERTED_LETTERS:
        return False
    return _is_subsequence(word, token)


def _token_variants(text: str) -> list[str]:
    """Build normalized token forms, including punctuation/space-obfuscated runs."""
    clean = _clean(text, keep_stars=True)
    variants = []
    for token in clean.split():
        compact = _compact(token.replace("*", ""))
        if compact:
            variants.append(compact)

    # Joining short tokens catches "b a d" and "b.a.d" style spacing.
    parts = [p for p in clean.split() if p]
    run = ""
    for part in parts:
        c = _compact(part.replace("*", ""))
        if len(c) == 1:
            run += c
        else:
            if run:
                variants.append(run)
            run = ""
    if run:
        variants.append(run)
    return variants


def _wildcard_match(token: str, word: str) -> bool:
    """Match '*' as an arbitrary single-character placeholder."""
    token = _compact(token.replace("*", "")) if "*" not in token else token
    if len(token) != len(word) or "*" not in token:
        return False
    return all(tc == "*" or tc == wc for tc, wc in zip(token, word))


def _punctuation_insensitive_forms(content: str) -> list[str]:
    """Return compact chunks formed by removing separators/punctuation."""
    normalized = _clean(content, keep_stars=True)
    # Keep each whitespace-separated token and also the entire message with
    # separators removed. The latter catches f.u.c.k and f-u-c-k.
    forms = [normalized]
    forms.extend(normalized.split())
    forms.append(_compact(normalized))
    return [f for f in forms if f]


def find_filter_match(content: str, filter_words: list[str], mode: str = "aggressive") -> str | None:
    """Aggressive blocked-word matching with layered anti-bypass checks.

    Handles case changes, Unicode normalization, accents, homoglyphs,
    leetspeak, zero-width characters, punctuation, whitespace/letter spacing,
    repeated letters, '*' obfuscation, and up to MAX_INSERTED_LETTERS extra
    letters around/inside a blocked term when the resulting token is only a
    little longer than the blocked term.

    No text filter can literally guarantee detection of every bypass. This
    deliberately favors catching common obfuscations while keeping length
    limits so short words do not trigger on ordinary long words.

    mode="strict" only does whole-word matching (after case/leetspeak/accent
    normalization) — far fewer false positives, but easier to bypass.
    """
    if not content or not filter_words:
        return None

    text = _clean(content, keep_stars=True)
    compact_message = _compact(content)
    tokens = _token_variants(content)
    forms = _punctuation_insensitive_forms(content)

    for raw_word in filter_words:
        word = _clean(raw_word)
        if not word:
            continue

        compact_word = _compact(word)
        if not compact_word:
            continue

        # 1) Normal word/phrase matching after normalization.
        # Remove stars here because asterisks are often inserted as separators.
        text_no_star = text.replace("*", "")
        if re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", text_no_star):
            return raw_word

        if mode == "strict":
            continue

        # 2) Punctuation / whitespace / zero-width bypasses.
        if compact_word in compact_message:
            return raw_word

        # 3) '*' wildcard forms, including asterisks between letters.
        for token in text.split():
            if "*" in token and _wildcard_match(token, compact_word):
                return raw_word

        # 4) Letter-by-letter spacing and punctuation splitting.
        for form in forms:
            if compact_word in _compact(form):
                return raw_word

        # 5) Small insertion tolerance. Catches intentional extra letters
        # such as "wordx", "xword", and "woXrd" while remaining bounded.
        # For very short terms, only one inserted character is allowed.
        allowed = 1 if len(compact_word) <= 3 else MAX_INSERTED_LETTERS
        for token in tokens:
            if len(token) <= len(compact_word) + allowed and len(token) > len(compact_word):
                if _is_subsequence(compact_word, token):
                    return raw_word

        # 6) Consecutive repeated-character bypass after normalization.
        squashed = REPEATED_LETTER.sub(r"\1", compact_message)
        if compact_word in squashed:
            return raw_word

    return None


def normalize_for_duplicate_check(text: str) -> str:
    """Looser normalization for spam duplicate detection — just case and
    whitespace, so 'hey check this out' and 'HEY  check   this out' count
    as the same spammed message."""
    return WHITESPACE.sub(" ", text.strip().lower())


# ---------- tuning ----------
# These are only the DEFAULTS. Every server can override them with
# `,filter set <option> <value>` (stored in the filter_config table).
SPAM_MESSAGE_COUNT = 5          # N messages...
SPAM_WINDOW_SECONDS = 5         # ...within T seconds = flood spam
DUPLICATE_MESSAGE_COUNT = 3     # the same message repeated N times...
DUPLICATE_WINDOW_SECONDS = 20   # ...within T seconds = duplicate spam
MASS_MENTION_THRESHOLD = 5      # mentions in a single message = mention spam
INVITE_TIMEOUT_MINUTES = 5
WORD_TIMEOUT_MINUTES = 5

EMOJI_PATTERN = re.compile(r"<a?:\w{2,}:\d+>|[\U0001F300-\U0001FAFF\u2600-\u27BF]")
CAPS_MIN_LETTERS = 10  # ignore short messages for the caps filter

# Punishments that can be combined for a filter hit, e.g. `timeout+warn+dm`.
# The offending message is ALWAYS deleted ("delete" on its own = just remove it).
FILTER_ACTIONS = ("delete", "warn", "timeout", "kick", "ban", "dm")


def parse_actions(value: str | None) -> list[str]:
    parts = [p for p in re.split(r"[,+&/\s]+", (value or "").lower()) if p]
    actions = [p for p in parts if p in FILTER_ACTIONS]
    return actions or ["delete"]


def describe_actions(value: str | None) -> str:
    return " + ".join(parse_actions(value))


# option name -> (column, kind, min, max_or_choices, description)
FILTER_OPTIONS = {
    "flood_messages": ("flood_messages", "int", 2, 30, "Messages within the flood window that count as spam"),
    "flood_seconds": ("flood_seconds", "int", 1, 60, "Length of the flood window in seconds"),
    "duplicate_count": ("duplicate_count", "int", 2, 20, "Identical messages that count as duplicate spam"),
    "duplicate_seconds": ("duplicate_seconds", "int", 5, 300, "Window (seconds) for duplicate-message detection"),
    "mention_limit": ("mention_limit", "int", 2, 50, "Mentions in one message that count as mass-mention spam"),
    "caps_percent": ("caps_percent", "int", 0, 100, "Max % of CAPITAL letters allowed (0 = caps filter off)"),
    "emoji_limit": ("emoji_limit", "int", 0, 100, "Max emojis in one message (0 = emoji filter off)"),
    "spam_action": ("spam_action", "actions", None, None, "What happens to spammers (combine: delete, warn, timeout, kick, ban, dm)"),
    "word_action": ("word_action", "actions", None, None, "What happens on a blocked word (combine: delete, warn, timeout, kick, ban, dm)"),
    "invite_action": ("invite_action", "actions", None, None, "What happens on an invite link (combine: delete, warn, timeout, kick, ban, dm)"),
    "timeout_minutes": ("timeout_minutes", "int", 1, 40320, "Timeout length in minutes (for timeout actions + invites)"),
    "match_mode": ("match_mode", "choice", ("aggressive", "strict"), None, "aggressive = catches bypasses, strict = whole words only"),
    "use_global_words": ("use_global_words", "bool", None, None, "Also apply the bot-wide blocked word list (on/off)"),
}

# Optional image OCR. Set GEMINI_API_KEY in the deployment environment to
# enable checking text embedded inside uploaded images/GIFs.
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
MAX_IMAGE_BYTES = 19 * 1024 * 1024
IMAGE_OCR_TIMEOUT = 12



class Filter(commands.Cog):
    """Word filter, invite link filter, and multi-layer spam detection.
    Checks new messages, edited messages, and supports a manual backfill
    scan (,filter scan) over recent channel history."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (guild_id, user_id) -> deque of message timestamps, for flood detection
        self.message_times: dict[tuple[int, int], deque] = defaultdict(deque)
        # (guild_id, user_id) -> deque of (timestamp, normalized_content), for duplicate detection
        self.recent_contents: dict[tuple[int, int], deque] = defaultdict(deque)
        self.auto_scan.start()

    def cog_unload(self):
        self.auto_scan.cancel()

    # ---------- config helpers ----------

    @staticmethod
    def _cfg(config, key: str, default):
        try:
            value = config[key]
        except (IndexError, KeyError):
            return default
        return default if value is None else value

    async def _words_for(self, guild_id: int, config) -> list[str]:
        words = list(await db.get_guild_filter_words(guild_id))
        if self._cfg(config, "use_global_words", 1):
            words += [w for w in await db.get_global_filter_words() if w not in words]
        return words

    async def _is_exempt(self, message: discord.Message) -> bool:
        channels, roles = await db.get_filter_exempt(message.guild.id)
        if not channels and not roles:
            return False
        channel = message.channel
        ids = {channel.id, getattr(channel, "category_id", None), getattr(channel, "parent_id", None)}
        if channels & ids:
            return True
        if roles and isinstance(message.author, discord.Member):
            return any(r.id in roles for r in message.author.roles)
        return False

    @staticmethod
    def _parse_bool(value: str) -> bool | None:
        v = value.strip().lower()
        if v in ("on", "enable", "enabled", "true", "yes", "1"):
            return True
        if v in ("off", "disable", "disabled", "false", "no", "0"):
            return False
        return None

    @commands.hybrid_group(name="filter", invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_group(self, ctx: commands.Context):
        await ctx.invoke(self.filter_list)

    @filter_group.command(name="list", aliases=["settings"], description="Show this server's filter settings and blocked words.")
    @commands.has_permissions(manage_guild=True)
    async def filter_list(self, ctx: commands.Context):
        config = await db.get_filter_config(ctx.guild.id)
        guild_words = await db.get_guild_filter_words(ctx.guild.id)
        global_words = await db.get_global_filter_words()
        ex_channels, ex_roles = await db.get_filter_exempt(ctx.guild.id)
        c = lambda k, d: self._cfg(config, k, d)

        embed = discord.Embed(title="Filter Settings", color=discord.Color.blurple())
        embed.add_field(name="Spam filter", value="✅" if config["spam"] else "❌")
        embed.add_field(name="Invite filter", value="✅" if config["invites"] else "❌")
        embed.add_field(name="Word matching", value=f"`{c('match_mode', 'aggressive')}`")
        embed.add_field(
            name="Spam limits",
            value=(
                f"Flood: **{c('flood_messages', SPAM_MESSAGE_COUNT)}** msgs / **{c('flood_seconds', SPAM_WINDOW_SECONDS)}**s\n"
                f"Duplicates: **{c('duplicate_count', DUPLICATE_MESSAGE_COUNT)}** / **{c('duplicate_seconds', DUPLICATE_WINDOW_SECONDS)}**s\n"
                f"Mentions: **{c('mention_limit', MASS_MENTION_THRESHOLD)}** per message\n"
                f"Caps: **{c('caps_percent', 0) or 'off'}**{'%' if c('caps_percent', 0) else ''} · "
                f"Emojis: **{c('emoji_limit', 0) or 'off'}**"
            ),
            inline=False,
        )
        embed.add_field(
            name="Actions",
            value=(
                f"Spam → `{describe_actions(c('spam_action', 'warn'))}`\n"
                f"Blocked word → `{describe_actions(c('word_action', 'timeout'))}`\n"
                f"Invite link → `{describe_actions(c('invite_action', 'timeout'))}`\n"
                f"Timeout length **{c('timeout_minutes', 5)}** min"
            ),
            inline=False,
        )
        embed.add_field(
            name="Exempt",
            value=(
                (", ".join(f"<#{i}>" for i in ex_channels) or "No channels") + "\n"
                + (", ".join(f"<@&{i}>" for i in ex_roles) or "No roles")
            )[:1024],
            inline=False,
        )
        embed.add_field(
            name=f"Server blocked words ({len(guild_words)})",
            value=(", ".join(f"`{w}`" for w in guild_words)[:1024] or "None — add with `filter words add`"),
            inline=False,
        )
        embed.add_field(
            name=f"Global blocked words ({len(global_words)}) — {'applied' if c('use_global_words', 1) else 'NOT applied here'}",
            value=f"{len(global_words)} word(s) set by the bot owner (not shown).",
            inline=False,
        )
        embed.set_footer(text="Change settings with: filter set <option> <value>")
        await ctx.send(embed=embed)

    # ----- per-server blocked words -----

    @filter_group.group(name="words", invoke_without_command=True, description="Manage this server's own blocked words.")
    @commands.has_permissions(manage_guild=True)
    async def filter_words(self, ctx: commands.Context):
        words = await db.get_guild_filter_words(ctx.guild.id)
        await ctx.send(
            f"**Server blocked words ({len(words)}):** " + (", ".join(f"`{w}`" for w in words)[:1800] or "None")
        )

    @filter_words.command(name="add", description="Block word(s) in THIS server only.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(words="Word(s) or phrases to block — separate multiple with commas or new lines")
    async def filter_words_add(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        if not word_list:
            return await ctx.send("No valid words provided.")
        for word in word_list:
            await db.add_guild_filter_word(ctx.guild.id, word)
        await ctx.send(f"Added {len(word_list)} word(s) to this server's blocked list.")

    @filter_words.command(name="remove", description="Unblock word(s) in THIS server.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(words="Word(s) to unblock — separate multiple with commas or new lines")
    async def filter_words_remove(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        removed = 0
        for word in word_list:
            removed += await db.remove_guild_filter_word(ctx.guild.id, word)
        await ctx.send(f"Removed {removed} word(s) from this server's blocked list.")

    # ----- bot-wide blocked words (owner only) -----

    @filter_group.command(name="add", description="[Bot owner] Add word(s) to the GLOBAL blocked list — applies to every server.")
    @commands.is_owner()
    @app_commands.describe(words="Word(s) to block — separate multiple with commas or new lines")
    async def filter_add(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        if not word_list:
            return await ctx.send("No valid words provided.")
        for word in word_list:
            await db.add_global_filter_word(word)
        await ctx.send(f"Added {len(word_list)} word(s) to the global blocked word list (applies everywhere).")

    @filter_group.command(name="remove", description="[Bot owner] Remove word(s) from the GLOBAL blocked list.")
    @commands.is_owner()
    @app_commands.describe(words="Word(s) to unblock — separate multiple with commas or new lines")
    async def filter_remove(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        if not word_list:
            return await ctx.send("No valid words provided.")
        for word in word_list:
            await db.remove_global_filter_word(word)
        await ctx.send(f"Removed {len(word_list)} word(s) from the global blocked word list.")

    # ----- toggles / settings -----

    @filter_group.command(name="invites")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(state="on or off")
    async def filter_invites(self, ctx: commands.Context, state: str):
        value = self._parse_bool(state)
        if value is None:
            return await ctx.send("Use `on` or `off`.")
        await db.set_filter_config(ctx.guild.id, invites=int(value))
        config = await db.get_filter_config(ctx.guild.id)
        await ctx.send(
            f"Invite link filter: **{'on' if value else 'off'}** "
            f"(action: `{describe_actions(self._cfg(config, 'invite_action', 'timeout'))}` — change with `filter set invite_action`)"
        )

    @filter_group.command(name="spam")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(state="on or off")
    async def filter_spam(self, ctx: commands.Context, state: str):
        value = self._parse_bool(state)
        if value is None:
            return await ctx.send("Use `on` or `off`.")
        await db.set_filter_config(ctx.guild.id, spam=int(value))
        await ctx.send(f"Spam filter: **{'on' if value else 'off'}**")

    @filter_group.command(name="set", description="Change a filter option, e.g. `filter set flood_messages 8`.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(option="Which setting to change", value="New value (see `filter set` with no value for help)")
    @app_commands.choices(option=[app_commands.Choice(name=k, value=k) for k in FILTER_OPTIONS])
    async def filter_set(self, ctx: commands.Context, option: str, value: str = None):
        option = option.lower()
        spec = FILTER_OPTIONS.get(option)
        if spec is None:
            names = ", ".join(f"`{k}`" for k in FILTER_OPTIONS)
            return await ctx.send(f"Unknown option. Options: {names}")
        column, kind, lo, hi, desc = spec

        if value is None:
            if kind == "int":
                rng = f"a number from {lo} to {hi}"
            elif kind == "choice":
                rng = "one of " + ", ".join(f"`{c}`" for c in lo)
            elif kind == "actions":
                rng = (
                    "any mix of " + ", ".join(f"`{a}`" for a in FILTER_ACTIONS)
                    + " joined with `+`, e.g. `timeout+warn+dm`. The message is always deleted"
                )
            else:
                rng = "`on` or `off`"
            return await ctx.send(f"`{option}` — {desc}. Value: {rng}.")

        if kind == "int":
            try:
                number = int(value.strip().rstrip("%"))
            except ValueError:
                return await ctx.send(f"`{option}` needs a number from {lo} to {hi}.")
            if not lo <= number <= hi:
                return await ctx.send(f"`{option}` must be between {lo} and {hi}.")
            stored = number
        elif kind == "choice":
            stored = value.strip().lower()
            if stored not in lo:
                return await ctx.send(f"`{option}` must be one of: " + ", ".join(f"`{c}`" for c in lo))
        elif kind == "actions":
            tokens = [p for p in re.split(r"[,+&/\s]+", value.lower()) if p]
            bad = [t for t in tokens if t not in FILTER_ACTIONS]
            if bad or not tokens:
                return await ctx.send(
                    f"Unknown action(s): {', '.join(f'`{b}`' for b in bad) or '(none given)'}. "
                    "Use any of: " + ", ".join(f"`{a}`" for a in FILTER_ACTIONS) + " joined with `+`."
                )
            if "kick" in tokens and "ban" in tokens:
                return await ctx.send("Pick either `kick` or `ban`, not both.")
            stored = "+".join(dict.fromkeys(tokens))
        else:
            parsed = self._parse_bool(value)
            if parsed is None:
                return await ctx.send(f"`{option}` must be `on` or `off`.")
            stored = int(parsed)

        await db.set_filter_config(ctx.guild.id, **{column: stored})
        shown = describe_actions(stored) if kind == "actions" else value.strip()
        await ctx.send(f"✅ `{option}` set to **{shown}**.")

    @filter_group.group(name="exempt", invoke_without_command=True, description="Channels/roles the filter ignores.")
    @commands.has_permissions(manage_guild=True)
    async def filter_exempt(self, ctx: commands.Context):
        await ctx.send("Use `filter exempt channel <#channel>` or `filter exempt role <@role>` (run again to undo).")

    @filter_exempt.command(name="channel", description="Toggle a channel (or category) the filter ignores.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(channel="Channel or category to exempt (run again to remove)")
    async def filter_exempt_channel(self, ctx: commands.Context, channel: discord.abc.GuildChannel):
        now_exempt = await db.toggle_filter_exempt(ctx.guild.id, "channel", channel.id)
        await ctx.send(f"{channel.mention} is now **{'exempt from' if now_exempt else 'covered by'}** the filter.")

    @filter_exempt.command(name="role", description="Toggle a role the filter ignores.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(role="Role to exempt (run again to remove)")
    async def filter_exempt_role(self, ctx: commands.Context, role: discord.Role):
        now_exempt = await db.toggle_filter_exempt(ctx.guild.id, "role", role.id)
        await ctx.send(f"{role.mention} is now **{'exempt from' if now_exempt else 'covered by'}** the filter.")

    @filter_group.command(name="reset", description="Reset spam limits and actions to their defaults.")
    @commands.has_permissions(manage_guild=True)
    async def filter_reset(self, ctx: commands.Context):
        await db.set_filter_config(
            ctx.guild.id,
            flood_messages=SPAM_MESSAGE_COUNT, flood_seconds=SPAM_WINDOW_SECONDS,
            duplicate_count=DUPLICATE_MESSAGE_COUNT, duplicate_seconds=DUPLICATE_WINDOW_SECONDS,
            mention_limit=MASS_MENTION_THRESHOLD, caps_percent=0, emoji_limit=0,
            spam_action="warn", word_action="timeout", invite_action="timeout", timeout_minutes=5,
            match_mode="aggressive", use_global_words=1,
        )
        await ctx.send("✅ Filter limits and actions reset to defaults (blocked words and exemptions were kept).")

    @filter_group.command(name="scan", description="Re-check recent messages in this channel against the current filter.")
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(manage_messages=True, moderate_members=True)
    @app_commands.describe(amount="How many recent messages to scan (default 200, max 1000)")
    async def filter_scan(self, ctx: commands.Context, amount: commands.Range[int, 1, 1000] = 200):
        status = await ctx.send(f"🔍 Scanning the last {amount} messages in this channel...")
        caught = 0
        async for message in ctx.channel.history(limit=amount, before=status):
            try:
                actioned = await self._check_message(message)
                if actioned:
                    caught += 1
            except discord.HTTPException:
                continue
        await status.edit(content=f"✅ Scan complete — {caught} message(s) actioned.")

    @tasks.loop(minutes=15)
    async def auto_scan(self):
        for guild in self.bot.guilds:
            config = await db.get_filter_config(guild.id)
            words = await self._words_for(guild.id, config)
            if not words and not config["invites"]:
                continue  # nothing this guild wants auto-checked

            for channel in guild.text_channels:
                try:
                    async for message in channel.history(limit=50):
                        try:
                            await self._check_message(message)
                        except discord.HTTPException:
                            continue
                except (discord.Forbidden, discord.HTTPException):
                    continue

    @auto_scan.before_loop
    async def before_auto_scan(self):
        await self.bot.wait_until_ready()

    async def _apply_action(self, message: discord.Message, reason: str, action: str, minutes: int):
        """Run the server's configured actions for a filter hit.

        `action` is a combination such as "timeout+warn+dm". The message is always
        deleted first; then, in order: dm, warn, then ONE of kick / ban / timeout.
        Every step is best-effort so a missing permission never stops the others.
        """
        acts = parse_actions(action)
        member = message.author
        done = ["message deleted"]

        try:
            await message.delete()
        except discord.HTTPException:
            pass

        if "dm" in acts:
            try:
                await member.send(f"Your message in **{message.guild.name}** was removed — {reason}.")
                done.append("DM'd")
            except discord.HTTPException:
                pass

        if "warn" in acts and isinstance(member, discord.Member):
            try:
                await db.add_warning(
                    message.guild.id, member.id,
                    self.bot.user.id if self.bot.user else 0, reason,
                )
                done.append("warned")
            except Exception:
                pass

        if "ban" in acts:
            try:
                await message.guild.ban(member, reason=f"Filter: {reason}", delete_message_seconds=0)
                done.append("banned")
            except discord.HTTPException:
                pass
        elif "kick" in acts and isinstance(member, discord.Member):
            try:
                await member.kick(reason=f"Filter: {reason}")
                done.append("kicked")
            except discord.HTTPException:
                pass
        elif "timeout" in acts and isinstance(member, discord.Member):
            try:
                await member.timeout(datetime.timedelta(minutes=minutes), reason=f"Filter: {reason}")
                done.append(f"timed out {minutes}m")
            except discord.HTTPException:
                pass

        try:
            await message.channel.send(
                f"{member.mention} — {reason}. ({', '.join(done[1:]) or 'message removed'})",
                delete_after=8,
            )
        except discord.HTTPException:
            pass

        key = (message.guild.id, member.id)
        self.message_times.pop(key, None)
        self.recent_contents.pop(key, None)

    async def _ocr_attachment(self, attachment: discord.Attachment) -> str:
        """Extract visible text from an image using Gemini vision.

        OCR is optional: if GEMINI_API_KEY is not configured, the normal text
        filter continues to work without making an external request.
        """
        if not GEMINI_API_KEY:
            return ""

        content_type = (attachment.content_type or "").lower()
        filename = attachment.filename.lower()

        image_types = {
            "image/png",
            "image/jpeg",
            "image/jpg",
            "image/webp",
            "image/gif",
        }
        if content_type not in image_types and not filename.endswith(
            (".png", ".jpg", ".jpeg", ".webp", ".gif")
        ):
            return ""

        if attachment.size > MAX_IMAGE_BYTES:
            return ""

        try:
            image_bytes = await attachment.read()
            if not image_bytes:
                return ""

            mime = content_type if content_type in image_types else "image/jpeg"

            prompt = (
                "Analyze this uploaded image for server content moderation. "
                "First read any clearly visible text, then classify the visual "
                "content. Return ONLY one line in this exact format: "
                "CATEGORY=<NONE|NUDITY|SEXUAL|GORE|BLOOD|GRAPHIC_VIOLENCE|OTHER_BLOCKED>; "
                "TEXT=<visible text>. "
                "Use NUDITY for exposed genitals/nudity, SEXUAL for explicit sexual "
                "acts or pornographic imagery, GORE for graphic injury/body trauma, "
                "BLOOD for prominent blood, and GRAPHIC_VIOLENCE for graphic violent "
                "imagery. Use NONE when none of these are present. Do not infer or "
                "guess; only classify what is visibly present. If there is no readable "
                "text, use an empty TEXT value."
            )

            payload = {
                "contents": [{
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": mime,
                                "data": base64.b64encode(image_bytes).decode("ascii"),
                            }
                        },
                    ]
                }],
                "generationConfig": {
                    "temperature": 0,
                    "maxOutputTokens": 1024,
                },
            }

            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{urllib.parse.quote(GEMINI_MODEL, safe='')}:generateContent"
                f"?key={urllib.parse.quote(GEMINI_API_KEY, safe='')}"
            )

            timeout = aiohttp.ClientTimeout(total=IMAGE_OCR_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload) as response:
                    if response.status >= 400:
                        return ""

                    data = await response.json(content_type=None)

            candidates = data.get("candidates") or []
            if not candidates:
                return ""

            parts = (
                candidates[0]
                .get("content", {})
                .get("parts", [])
            )

            result = " ".join(
                str(part.get("text", ""))
                for part in parts
                if isinstance(part, dict) and part.get("text")
            ).strip()
            return result

        except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException):
            return ""
        except Exception:
            return ""

    async def _check_image_attachments(
        self, message: discord.Message, filter_words: list[str], mode: str = "aggressive"
    ) -> str | None:
        """OCR image attachments and run the exact same bypass-resistant
        blocked-word matcher against the extracted text."""
        if not filter_words or not message.attachments or not GEMINI_API_KEY:
            return None

        blocked_categories = {
            "NUDITY", "SEXUAL", "GORE", "BLOOD", "GRAPHIC_VIOLENCE", "OTHER_BLOCKED"
        }

        for attachment in message.attachments:
            extracted = await self._ocr_attachment(attachment)
            if not extracted:
                continue

            category_match = re.search(r"CATEGORY\s*=\s*([A-Z_]+)", extracted, re.IGNORECASE)
            if category_match and category_match.group(1).upper() in blocked_categories:
                return category_match.group(1).upper()

            text_match = re.search(r"TEXT\s*=\s*(.*)$", extracted, re.IGNORECASE | re.DOTALL)
            visible_text = text_match.group(1).strip() if text_match else extracted
            matched = find_filter_match(visible_text, filter_words, mode)
            if matched:
                return matched

        return None

    async def _check_message(self, message: discord.Message) -> bool:
        """Runs the word-filter and invite-filter checks on a message
        (used for new messages, edited messages, and ,filter scan).
        Returns True if the message was actioned."""
        if message.author.bot or message.guild is None:
            return False
        if isinstance(message.author, discord.Member) and message.author.guild_permissions.manage_messages:
            return False  # don't filter staff
        # Image-only messages have no message.content, so do not return early.
        # We still need to inspect their attachments for OCR.
        config = await db.get_filter_config(message.guild.id)
        if await self._is_exempt(message):
            return False

        words = await self._words_for(message.guild.id, config)
        mode = self._cfg(config, "match_mode", "aggressive")
        action = self._cfg(config, "word_action", "timeout")
        minutes = self._cfg(config, "timeout_minutes", WORD_TIMEOUT_MINUTES)

        # Check normal text first.
        matched = find_filter_match(message.content, words, mode) if message.content and words else None
        if matched:
            await self._apply_action(message, "using a blocked word", action, minutes)
            return True

        # Then inspect image attachments. This catches blocked words rendered
        # inside screenshots, memes, photos, GIFs, etc. when OCR can read them.
        image_match = await self._check_image_attachments(message, words, mode)
        if image_match:
            await self._apply_action(message, "a blocked word in an image", action, minutes)
            return True

        if config["invites"] and message.content:
            stripped = WHITESPACE.sub("", message.content)
            if INVITE_PATTERN.search(stripped):
                await self._apply_action(
                    message, "posting an invite link",
                    self._cfg(config, "invite_action", "timeout"), minutes,
                )
                return True

        return False

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return

        actioned = await self._check_message(message)
        if actioned:
            return

        # Spam detection — independent layers, live-tracking only
        # (doesn't apply to ,filter scan, which works on message content alone).
        config = await db.get_filter_config(message.guild.id)
        if not config["spam"]:
            return
        if isinstance(message.author, discord.Member) and message.author.guild_permissions.manage_messages:
            return
        if await self._is_exempt(message):
            return

        c = lambda k, d: self._cfg(config, k, d)
        flood_n, flood_s = c("flood_messages", SPAM_MESSAGE_COUNT), c("flood_seconds", SPAM_WINDOW_SECONDS)
        dup_n, dup_s = c("duplicate_count", DUPLICATE_MESSAGE_COUNT), c("duplicate_seconds", DUPLICATE_WINDOW_SECONDS)
        mention_limit = c("mention_limit", MASS_MENTION_THRESHOLD)
        caps_percent, emoji_limit = c("caps_percent", 0), c("emoji_limit", 0)
        action, minutes = c("spam_action", "warn"), c("timeout_minutes", 5)

        key = (message.guild.id, message.author.id)
        now = time.time()

        # Layer 1: mass mentions in a single message
        mention_count = len(message.mentions) + len(message.role_mentions)
        if mention_count >= mention_limit:
            return await self._apply_action(message, "mass mentions", action, minutes)

        # Layer 2: message flood (N messages in T seconds)
        times = self.message_times[key]
        times.append(now)
        while times and now - times[0] > flood_s:
            times.popleft()
        if len(times) >= flood_n:
            return await self._apply_action(
                message, f"Spam ({flood_n} messages within {flood_s} seconds)", action, minutes
            )

        # Layer 3: the same message repeated several times, even if
        # spaced out enough to dodge the flood check above.
        if message.content.strip():
            normalized = normalize_for_duplicate_check(message.content)
            recents = self.recent_contents[key]
            recents.append((now, normalized))
            while recents and now - recents[0][0] > dup_s:
                recents.popleft()
            matching = sum(1 for _, ch in recents if ch == normalized)
            if matching >= dup_n:
                return await self._apply_action(message, "repeating the same message", action, minutes)

        # Layer 4 (optional): too many capital letters
        if caps_percent and message.content:
            letters = [ch for ch in message.content if ch.isalpha()]
            if len(letters) >= CAPS_MIN_LETTERS:
                upper = sum(1 for ch in letters if ch.isupper())
                if upper * 100 / len(letters) > caps_percent:
                    return await self._apply_action(message, "excessive caps", action, minutes)

        # Layer 5 (optional): too many emojis
        if emoji_limit and message.content:
            if len(EMOJI_PATTERN.findall(message.content)) > emoji_limit:
                return await self._apply_action(message, "too many emojis", action, minutes)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if after.author.bot or after.guild is None or before.content == after.content:
            return
        await self._check_message(after)


async def setup(bot: commands.Bot):
    await bot.add_cog(Filter(bot))
