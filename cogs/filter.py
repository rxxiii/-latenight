import datetime
import logging
import os
import json
import re
from typing import Optional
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
from cogs import style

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
_log = logging.getLogger("bleedclone")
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
    "use_global_words": ("use_global_words", "bool", None, None, "Also apply the bot-owner's shared word list (off by default)"),
    "gif_scan": ("gif_scan", "bool", None, None, "Scan GIFs (names, titles, tags, links) for blocked words (on/off)"),
    "gif_nsfw": ("gif_nsfw", "bool", None, None, "Remove GIFs/images containing nudity or gore — needs GEMINI_API_KEY (on/off)"),
    "nsfw_action": ("nsfw_action", "actions", None, None, "What happens on explicit GIFs (combine: delete, warn, timeout, kick, ban, dm)"),
    "scan_staff": ("scan_staff", "bool", None, None, "Also scan messages from staff (good for testing; off by default)"),
    "gif_ocr": ("gif_ocr", "bool", None, None, "Also read text inside GIF frames — needs GEMINI_API_KEY (on/off)"),
}

# Optional image OCR. Set GEMINI_API_KEY in the deployment environment to
# enable checking text embedded inside uploaded images/GIFs.
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
# Separate on/off switch from the key itself, so Gemini scanning can be toggled
# off temporarily without touching (and risking losing) the actual key value
# in Railway. Set GEMINI_SCAN_ENABLED=false to disable; unset/anything else = on.
GEMINI_SCAN_ENABLED = os.getenv("GEMINI_SCAN_ENABLED", "true").strip().lower() != "false"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
# Tried in order if a model is retired (HTTP 404); the first one that works is remembered.
# gemini-2.5-flash-lite has been retired by Google (confirmed via live HTTP 404s
# in production logs) — it's been removed so every scan doesn't waste its first
# attempt on a model that will never come back.
GEMINI_FALLBACK_MODELS = ("gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-3.5-flash")
MAX_IMAGE_BYTES = 19 * 1024 * 1024
IMAGE_OCR_TIMEOUT = 12

# Fallback classifier used only when every Gemini model has failed (e.g. out of
# quota) — OpenAI's moderation endpoint is free and has its own separate quota,
# so it's a good second opinion when Gemini is down. It only classifies (no
# OCR), so TEXT is always empty from this path.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
# Separate on/off switch from the key itself, so the fallback can be toggled
# off without touching (and risking losing) the actual key value in Railway.
# Set OPENAI_FALLBACK_ENABLED=false to disable; unset/anything else = on.
OPENAI_FALLBACK_ENABLED = os.getenv("OPENAI_FALLBACK_ENABLED", "true").strip().lower() != "false"
OPENAI_MODERATION_URL = "https://api.openai.com/v1/moderations"
# Custom, lower-than-OpenAI's-own bar for the sexual categories specifically
# (see _openai_moderate) — this server has zero tolerance for nudity and
# OpenAI's default threshold missed real explicit content in production.
SEXUAL_SCORE_THRESHOLD = 0.15
# Explicit allow-list, per the user's own instructions: only act on actual
# blood/gore (including a "blood wall" — blood smeared/drawn somewhere, not
# just a wound), body parts being cut or bleeding, actual suicide/self-harm,
# and nudity/genitals. Everything else (hate, harassment, illicit, generic
# "violence" that isn't graphic) is deliberately ignored — "violence" alone
# already false-positived on normal horror-aesthetic selfies on this server.
ALLOWED_OPENAI_CATEGORIES = {
    "sexual", "sexual/minors",
    "violence/graphic",
    "self-harm", "self-harm/intent", "self-harm/instructions",
}
OPENAI_CATEGORY_MAP = {
    "sexual": "SEXUAL",
    "sexual/minors": "OTHER_BLOCKED",
    "violence/graphic": "GORE",
    "self-harm": "OTHER_BLOCKED",
    "self-harm/intent": "OTHER_BLOCKED",
    "self-harm/instructions": "OTHER_BLOCKED",
}



# ---------------------------------------------------------------------
# Extra filter modules (stored as JSON in filter_config.mods)
# module -> (default threshold, threshold meaning, default action, description)
# ---------------------------------------------------------------------
SPOILER_PATTERN = re.compile(r"\|\|.+?\|\|", re.S)
LINK_PATTERN = re.compile(r"(?:https?://|www\.)\S+", re.I)
EXTRA_MODULES = {
    "links": (0, "links allowed (0 = none)", "delete", "configure the links filter module"),
    "caps": (70, "max % capitals", "delete", "configure the caps filter module"),
    "crosspost": (3, "channels the same message may appear in", "delete", "configure the crosspost filter module"),
    "massmention": (5, "mentions per message", "delete+timeout", "configure the mass mention filter module"),
    "emoji": (10, "emojis per message", "delete", "configure the emoji filter module"),
    "spoilers": (3, "spoiler tags per message", "delete", "configure the spoilers filter module"),
    "newlines": (10, "line breaks per message", "delete", "configure the newlines filter module"),
}
CORE_MODULES = ("invites", "spam", "nsfw")
ALL_MODULES = tuple(EXTRA_MODULES) + CORE_MODULES
MODULE_ORDER = {"links": 4, "invites": 5, "caps": 6, "spam": 7, "crosspost": 8, "massmention": 9,
                "emoji": 10, "spoilers": 11, "newlines": 12, "nsfw": 13}


def load_mods(config) -> dict:
    try:
        return json.loads(config["mods"] or "{}")
    except (ValueError, TypeError, KeyError, IndexError):
        return {}


def mod_settings(config, name: str) -> dict:
    d = EXTRA_MODULES[name]
    out = {"on": 0, "threshold": d[0], "action": d[2]}
    out.update(load_mods(config).get(name, {}))
    return out


# ============================================================
# Native Discord AutoMod sync for `,filter add`/`,filter remove`
# ============================================================

AUTOMOD_RULE_BASE_NAME = "Block Custom Words"
AUTOMOD_MAX_KEYWORDS_PER_RULE = 1000
AUTOMOD_MAX_KEYWORD_LENGTH = 60
AUTOMOD_RULE_NAME_RE = re.compile(r"^" + re.escape(AUTOMOD_RULE_BASE_NAME) + r"(?: (\d+))?$")


def _automod_rule_index(name: str) -> Optional[int]:
    m = AUTOMOD_RULE_NAME_RE.match(name)
    if not m:
        return None
    return int(m.group(1)) if m.group(1) else 1


async def sync_automod_custom_words(guild: discord.Guild, words: list[str]) -> Optional[str]:
    """Mirror `words` into native Discord AutoMod "Block Custom Words[ N]"
    rules (creating, updating, or deleting rules as needed). Returns an
    error message on failure, or None on success."""
    usable = sorted({w.lower() for w in words if w and len(w) <= AUTOMOD_MAX_KEYWORD_LENGTH})

    try:
        existing = await guild.fetch_automod_rules()
    except discord.Forbidden:
        return "I'm missing the **Manage Server** permission needed to manage AutoMod rules."
    except discord.HTTPException as e:
        return f"Discord rejected the AutoMod lookup: {e}"

    managed = {}
    for rule in existing:
        idx = _automod_rule_index(rule.name)
        if idx is not None:
            managed[idx] = rule

    chunks = [
        usable[i:i + AUTOMOD_MAX_KEYWORDS_PER_RULE]
        for i in range(0, len(usable), AUTOMOD_MAX_KEYWORDS_PER_RULE)
    ] or [[]]

    try:
        for i, chunk in enumerate(chunks, start=1):
            if not chunk and i not in managed:
                continue
            name = AUTOMOD_RULE_BASE_NAME if i == 1 else f"{AUTOMOD_RULE_BASE_NAME} {i}"
            trigger = discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=chunk)
            action = discord.AutoModRuleAction(type=discord.AutoModRuleActionType.block_message)
            if i in managed:
                await managed[i].edit(
                    name=name, trigger=trigger, actions=[action], enabled=True,
                    reason="Synced from ,filter add/remove",
                )
            else:
                await guild.create_automod_rule(
                    name=name, event_type=discord.AutoModRuleEventType.message_send,
                    trigger=trigger, actions=[action], enabled=True,
                    reason="Created by ,filter add",
                )

        for idx, rule in managed.items():
            if idx > len(chunks):
                try:
                    await rule.delete(reason="No longer needed by ,filter add/remove")
                except discord.HTTPException:
                    pass
    except discord.Forbidden:
        return "I'm missing the **Manage Server** permission needed to manage AutoMod rules."
    except discord.HTTPException as e:
        return f"Discord rejected the AutoMod update: {e}"

    return None


class ModuleSelect(discord.ui.Select):
    def __init__(self, dash: "FilterDashboard", options):
        self.dash = dash
        super().__init__(placeholder="Choose a filter module…", options=options)

    async def callback(self, interaction: discord.Interaction):
        self.dash.selected = self.values[0]
        await interaction.response.edit_message(embed=await self.dash.embed(), view=self.dash)


class FilterDashboard(discord.ui.View):
    """Interactive dashboard: pick a module, then toggle it."""

    def __init__(self, cog: "Filter", author_id: int, guild_id: int):
        super().__init__(timeout=180)
        self.cog, self.author_id, self.guild_id = cog, author_id, guild_id
        self.selected: Optional[str] = None
        self.message: Optional[discord.Message] = None
        self.add_item(ModuleSelect(self, [discord.SelectOption(label=m, value=m) for m in ALL_MODULES]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This dashboard isn't yours.", ephemeral=True)
            return False
        return True

    async def embed(self) -> discord.Embed:
        embed = discord.Embed(title="Filter dashboard", color=discord.Color.blurple())
        states = await self.cog.module_states(self.guild_id)
        embed.description = "\n".join(f"{'✅' if on else '❌'} **{m}**" for m, on in states.items())
        if self.selected:
            embed.add_field(name=f"Selected: {self.selected}", value=await self.cog.describe_module(self.guild_id, self.selected), inline=False)
            embed.set_footer(text=f"Change values with: filter {self.selected} <on|off> [threshold] [action]")
        else:
            embed.set_footer(text="Pick a module below to enable, disable or inspect it.")
        return embed

    async def _flip(self, interaction: discord.Interaction, on: bool):
        if not self.selected:
            return await interaction.response.send_message("Pick a module first.", ephemeral=True)
        await self.cog.set_module_state(self.guild_id, self.selected, on)
        await interaction.response.edit_message(embed=await self.embed(), view=self)

    @discord.ui.button(label="Enable", style=discord.ButtonStyle.success)
    async def enable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._flip(interaction, True)

    @discord.ui.button(label="Disable", style=discord.ButtonStyle.danger)
    async def disable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._flip(interaction, False)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


def _module_command(name: str):
    """A cog command registered under a private name; Filter.cog_load re-parents it
    as `filter <name>` (prefix-only) so it can't clash with top-level commands."""
    async def callback(self, ctx: commands.Context, state: Optional[str] = None,
                       threshold: Optional[int] = None, *, action: Optional[str] = None):
        await self.configure_module(ctx, name, state, threshold, action)

    callback.__qualname__ = f"Filter.mod_{name}"  # discord.py must see this as a method
    callback = commands.has_permissions(manage_guild=True)(callback)
    desc = EXTRA_MODULES[name][3] if name in EXTRA_MODULES else "configure the nsfw media filter module"
    return commands.command(
        name=f"__mod_{name}", hidden=True, description=desc,
        extras={"order": MODULE_ORDER[name], "perms": "Manage Server",
                "example": f"filter {name} on" + ("" if name == "nsfw" else " 5 delete+warn")},
    )(callback)


class Filter(commands.Cog):
    """Word filter, invite link filter, and multi-layer spam detection.
    Checks new messages, edited messages, and supports a manual backfill
    scan (,filter scan) over recent channel history."""

    _gemini_model: Optional[str] = None

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (guild_id, user_id) -> deque of message timestamps, for flood detection
        self.message_times: dict[tuple[int, int], deque] = defaultdict(deque)
        # (guild_id, user_id) -> deque of (timestamp, normalized_content), for duplicate detection
        self.recent_contents: dict[tuple[int, int], deque] = defaultdict(deque)
        self.crossposts: dict[tuple[int, int], deque] = defaultdict(deque)
        # message IDs already passed through auto_scan, so the same 50
        # messages per channel don't get reclassified (NSFW/gore included)
        # every single loop forever — see auto_scan for why this matters.
        self._auto_scanned: dict[int, bool] = {}
        self.auto_scan.start()

    MODULE_COMMANDS = tuple(EXTRA_MODULES) + ("nsfw",)

    def attach_modules(self):
        # Module commands are prefix-only subcommands of `filter` (keeps us under
        # Discord's 25-subcommand slash limit and avoids clashing with top-level
        # commands such as `emoji`).
        self._module_cmds = {}
        for cmd in self.get_commands():
            if cmd.name.startswith("__mod_"):
                name = cmd.name[len("__mod_"):]
                self.bot.remove_command(cmd.name)
                cmd.name = name
                cmd.hidden = False
                commands.Group.add_command(self.filter_group, cmd)
                self._module_cmds[name] = cmd

    def cog_unload(self):
        for name, cmd in getattr(self, "_module_cmds", {}).items():
            commands.Group.remove_command(self.filter_group, name)
            cmd.name = f"__mod_{name}"
        self.auto_scan.cancel()

    m_links = _module_command("links")
    m_caps = _module_command("caps")
    m_crosspost = _module_command("crosspost")
    m_massmention = _module_command("massmention")
    m_emoji = _module_command("emoji")
    m_spoilers = _module_command("spoilers")
    m_newlines = _module_command("newlines")
    m_nsfw = _module_command("nsfw")

    # ---------- extra module helpers ----------

    async def module_states(self, guild_id: int) -> dict:
        config = await db.get_filter_config(guild_id)
        gc = await db.get_guild_config(guild_id)
        out = {}
        for m in ALL_MODULES:
            if m in EXTRA_MODULES:
                out[m] = bool(mod_settings(config, m)["on"])
            elif m == "nsfw":
                out[m] = bool(gc["content_filter_enabled"])
            else:
                out[m] = bool(config[m])
        return out

    async def set_module_state(self, guild_id: int, module: str, on: bool):
        if module in EXTRA_MODULES:
            await self._save_module(guild_id, module, on=int(on))
        elif module == "nsfw":
            await db.set_guild_config(guild_id, content_filter_enabled=int(on))
        elif module in ("invites", "spam"):
            await db.set_filter_config(guild_id, **{module: int(on)})
        else:
            raise KeyError(module)

    async def _save_module(self, guild_id: int, module: str, **changes):
        config = await db.get_filter_config(guild_id)
        mods = load_mods(config)
        cur = mod_settings(config, module)
        cur.update(changes)
        mods[module] = cur
        await db.set_filter_config(guild_id, mods=json.dumps(mods))

    async def describe_module(self, guild_id: int, module: str) -> str:
        config = await db.get_filter_config(guild_id)
        if module in EXTRA_MODULES:
            m = mod_settings(config, module)
            return (f"{'✅ on' if m['on'] else '❌ off'}\nThreshold: **{m['threshold']}** ({EXTRA_MODULES[module][1]})\n"
                    f"Action: `{describe_actions(m['action'])}`")
        if module == "nsfw":
            gc = await db.get_guild_config(guild_id)
            return f"{'✅ on' if gc['content_filter_enabled'] else '❌ off'}\nAction: `{gc['content_filter_action'] or 'delete'}` (see `contentfilter` commands for log/action)"
        if module == "invites":
            return f"{'✅ on' if config['invites'] else '❌ off'}\nAction: `{describe_actions(self._cfg(config, 'invite_action', 'timeout'))}`"
        return f"{'✅ on' if config['spam'] else '❌ off'}\nAction: `{describe_actions(self._cfg(config, 'spam_action', 'warn'))}`"

    async def _toggle_module(self, ctx: commands.Context, module: str, on: bool):
        module = module.lower()
        if module not in ALL_MODULES:
            return await ctx.send("Module must be one of: " + ", ".join(f"`{m}`" for m in ALL_MODULES))
        await self.set_module_state(ctx.guild.id, module, on)
        await ctx.send(f"Filter module **{module}**: **{'enabled' if on else 'disabled'}**.")

    async def configure_module(self, ctx: commands.Context, module: str, state: Optional[str],
                               threshold: Optional[int], action: Optional[str]):
        if state is None:
            return await ctx.send(await self.describe_module(ctx.guild.id, module))
        on = self._parse_bool(state)
        if on is None:
            return await ctx.send("Use `on` or `off`.")
        changes = {"on": int(on)}
        if module in EXTRA_MODULES:
            if threshold is not None:
                changes["threshold"] = max(0, min(threshold, 1000))
            if action:
                tokens = [p for p in re.split(r"[,+&/\s]+", action.lower()) if p]
                bad = [t for t in tokens if t not in FILTER_ACTIONS]
                if bad or not tokens or ("kick" in tokens and "ban" in tokens):
                    return await ctx.send("Action: any of " + ", ".join(f"`{a}`" for a in FILTER_ACTIONS) + " joined with `+` (not both kick and ban).")
                changes["action"] = "+".join(dict.fromkeys(tokens))
            await self._save_module(ctx.guild.id, module, **changes)
        else:
            await self.set_module_state(ctx.guild.id, module, on)
        await ctx.send(f"**{module}** filter: **{'on' if on else 'off'}**\n" + await self.describe_module(ctx.guild.id, module))

    async def _log_hit(self, message: discord.Message, reason: str):
        config = await db.get_filter_config(message.guild.id)
        if not config["log_channel_id"]:
            return
        ch = message.guild.get_channel(config["log_channel_id"])
        if ch:
            embed = discord.Embed(title="Filter hit", description=f"{message.author.mention} in {message.channel.mention}: **{reason}**", color=discord.Color.orange())
            if message.content:
                embed.add_field(name="Message", value=message.content[:1000], inline=False)
            try:
                await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def _log_scan_failure(self, message: discord.Message, kind: str):
        """The NSFW scanner couldn't get a verdict at all (Gemini was down/rate-limited,
        every fallback model failed, etc) — that used to mean the media silently passed
        through unscanned with zero visibility. Flag it to the filter log channel so
        staff know to take a look themselves instead of assuming it was checked."""
        config = await db.get_filter_config(message.guild.id)
        if not config["log_channel_id"]:
            return
        ch = message.guild.get_channel(config["log_channel_id"])
        if not ch:
            return
        embed = discord.Embed(
            title="⚠️ NSFW scan failed — needs manual review",
            description=(
                f"Couldn't finish scanning a {kind} from {message.author.mention} in "
                f"{message.channel.mention} — the scan service was unavailable, so this "
                f"was **not** automatically checked for nudity/gore.\n\n"
                f"[Jump to message]({message.jump_url})"
            ),
            color=discord.Color.red(),
        )
        try:
            await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def _check_modules(self, message: discord.Message, config) -> bool:
        """Evaluate the extra modules. Returns True if the message was actioned."""
        if not load_mods(config):
            return False
        minutes = self._cfg(config, "timeout_minutes", 5)
        content = message.content or ""
        for name in EXTRA_MODULES:
            m = mod_settings(config, name)
            if not m["on"]:
                continue
            t = int(m["threshold"])
            reason = None
            if name == "links" and len(LINK_PATTERN.findall(content)) > t:
                reason = "posting links"
            elif name == "caps" and content:
                letters = [c for c in content if c.isalpha()]
                if len(letters) >= CAPS_MIN_LETTERS and sum(c.isupper() for c in letters) * 100 / len(letters) > t:
                    reason = "excessive caps"
            elif name == "massmention" and len(message.mentions) + len(message.role_mentions) >= max(t, 1):
                reason = "mass mentions"
            elif name == "emoji" and len(EMOJI_PATTERN.findall(content)) > t:
                reason = "too many emojis"
            elif name == "spoilers" and len(SPOILER_PATTERN.findall(content)) > t:
                reason = "too many spoilers"
            elif name == "newlines" and content.count("\n") > t:
                reason = "too many line breaks"
            elif name == "crosspost" and content.strip():
                key = (message.guild.id, message.author.id)
                now = time.time()
                norm = normalize_for_duplicate_check(content)
                q = self.crossposts[key]
                q.append((now, norm, message.channel.id))
                while q and now - q[0][0] > 60:
                    q.popleft()
                if len({ch for _, n, ch in q if n == norm}) >= max(t, 2):
                    reason = "crossposting the same message"
            if reason:
                await self._apply_action(message, reason, m["action"], minutes)
                return True
        return False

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
        if self._cfg(config, "use_global_words", 0):
            words += [w for w in await db.get_global_filter_words() if w not in words]
        return words

    async def _is_exempt(self, message: discord.Message) -> bool:
        channels, roles = await db.get_filter_exempt(message.guild.id)
        if message.author.id in await db.get_filter_exempt_users(message.guild.id):
            return True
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

    @commands.hybrid_group(name="filter", aliases=["automodfilter"], invoke_without_command=True, description="Word, link, spam and other message filters.")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def filter_group(self, ctx: commands.Context):
        await ctx.send_help(ctx.command)

    @filter_group.command(with_app_command=False, name="config", aliases=["settings"], description="view all filter settings and punishments", extras={"order": 19, "example": "filter config", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def filter_config_cmd(self, ctx: commands.Context):
        config = await db.get_filter_config(ctx.guild.id)
        guild_words = await db.get_guild_filter_words(ctx.guild.id)
        global_words = await db.get_global_filter_words()
        ex_channels, ex_roles = await db.get_filter_exempt(ctx.guild.id)
        c = lambda k, d: self._cfg(config, k, d)

        embed = discord.Embed(title="Filter Settings", color=discord.Color.blurple())
        states = await self.module_states(ctx.guild.id)
        embed.add_field(name="Modules", value=" · ".join(f"{'✅' if on else '❌'} {m}" for m, on in states.items()), inline=False)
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
                f"GIF scan **{'on' if c('gif_scan', 1) else 'off'}** · GIF frame OCR **{'on' if c('gif_ocr', 1) else 'off'}**\n"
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
            name="Shared word list",
            value=(f"{len(global_words)} word(s) from the bot owner — "
                   f"{'applied here' if c('use_global_words', 0) else 'NOT applied (words are per-server)'}"),
            inline=False,
        )
        embed.set_footer(text="Change settings with: filter set <option> <value>")
        await ctx.send(embed=embed)

    # ----- per-server blocked words -----

    @filter_group.group(with_app_command=False, name="words", invoke_without_command=True, description="configure the words filter module or add filtered words", extras={"order": 3, "example": "filter words add badword", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def filter_words(self, ctx: commands.Context):
        words = await db.get_guild_filter_words(ctx.guild.id)
        await ctx.send(
            f"**Server blocked words ({len(words)}):** " + (", ".join(f"`{w}`" for w in words)[:1800] or "None")
        )

    @filter_words.command(with_app_command=False, name="add", description="Block word(s) in THIS server only.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(words="Word(s) or phrases to block — separate multiple with commas or new lines")
    async def filter_words_add(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        if not word_list:
            return await ctx.send("No valid words provided.")
        for word in word_list:
            await db.add_guild_filter_word(ctx.guild.id, word)
        await ctx.send(f"Added {len(word_list)} word(s) to this server's blocked list.")

    @filter_words.command(with_app_command=False, name="remove", description="Unblock word(s) in THIS server.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(words="Word(s) to unblock — separate multiple with commas or new lines")
    async def filter_words_remove(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        removed = 0
        for word in word_list:
            removed += await db.remove_guild_filter_word(ctx.guild.id, word)
        await ctx.send(f"Removed {removed} word(s) from this server's blocked list.")

    # ----- choose the punishment -----

    @staticmethod
    def _split_actions(text: str) -> tuple[str, int | None] | None:
        """Parse 'timeout+warn 30' / 'ban' / 'delete dm' into (actions, minutes)."""
        minutes = None
        parts = []
        for tok in re.split(r"[\s,+&/]+", text.lower().strip()):
            if not tok:
                continue
            if tok.isdigit():
                minutes = max(1, min(int(tok), 40320))
            elif tok.rstrip("m").isdigit() and tok.endswith("m"):
                minutes = max(1, min(int(tok[:-1]), 40320))
            elif tok in FILTER_ACTIONS:
                parts.append(tok)
            else:
                return None
        if not parts:
            return None
        return "+".join(dict.fromkeys(parts)), minutes

    @filter_group.command(with_app_command=False, name="punish", description="choose the default punishment for saying a filtered word", extras={"order": 4, "example": "filter punish timeout+warn 30", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(actions="Any of: delete, warn, timeout, kick, ban, dm — combine with + (add minutes for timeout)")
    async def filter_punish(self, ctx: commands.Context, *, actions: str):
        parsed = self._split_actions(actions)
        if not parsed:
            return await ctx.send(f"Pick from: {', '.join(f'`{a}`' for a in FILTER_ACTIONS)} (combine with `+`, e.g. `timeout+warn 30`).")
        acts, minutes = parsed
        fields = {"word_action": acts}
        if minutes:
            fields["timeout_minutes"] = minutes
        await db.set_filter_config(ctx.guild.id, **fields)
        extra = f" ({minutes} min timeout)" if minutes else ""
        await style.ok(ctx, f"Default punishment for filtered words: `{describe_actions(acts)}`{extra}.")

    @filter_group.command(with_app_command=False, name="wordpunish", description="set a different punishment for one specific filtered word", extras={"order": 5, "example": "filter wordpunish badword ban", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(word="A word already on the list", actions="delete, warn, timeout, kick, ban, dm (combine with +) — or `default` to clear")
    async def filter_wordpunish(self, ctx: commands.Context, word: str, *, actions: str):
        word = word.lower().strip()
        if word not in await db.get_guild_filter_words(ctx.guild.id):
            return await ctx.send("That word isn't on this server's list. Add it first with `filter add`.")
        if actions.strip().lower() in ("default", "reset", "clear", "none"):
            await db.clear_word_action(ctx.guild.id, word)
            return await style.ok(ctx, f"`{word}` now uses the server default punishment.")
        parsed = self._split_actions(actions)
        if not parsed:
            return await ctx.send(f"Pick from: {', '.join(f'`{a}`' for a in FILTER_ACTIONS)} (combine with `+`), or `default`.")
        acts, minutes = parsed
        await db.set_word_action(ctx.guild.id, word, acts, minutes)
        await style.ok(ctx, f"Saying `{word}` now results in `{describe_actions(acts)}`" + (f" ({minutes} min)." if minutes else "."))

    @filter_group.command(with_app_command=False, name="gifs", description="turn GIF scanning for filtered words on or off", extras={"order": 6, "example": "filter gifs on", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(state="on or off", ocr="Also read text inside GIF frames (on/off, needs GEMINI_API_KEY)")
    async def filter_gifs(self, ctx: commands.Context, state: bool, ocr: Optional[bool] = None):
        fields = {"gif_scan": int(state)}
        if ocr is not None:
            fields["gif_ocr"] = int(ocr)
        await db.set_filter_config(ctx.guild.id, **fields)
        cfg = await db.get_filter_config(ctx.guild.id)
        note = "" if GEMINI_API_KEY else "\n⚠️ Frame OCR needs `GEMINI_API_KEY` on the bot; names/titles/tags/links are still scanned."
        await ctx.send(
            f"✅ GIF scanning **{'on' if state else 'off'}** · frame OCR **{'on' if self._cfg(cfg, 'gif_ocr', 1) else 'off'}**.{note}"
        )

    # ----- bot-wide blocked words (owner only) -----

    @filter_group.command(with_app_command=False, name="gadd", hidden=True, description="[Bot owner] Add word(s) to the GLOBAL blocked list — applies to every server.")
    @commands.is_owner()
    @app_commands.describe(words="Word(s) to block — separate multiple with commas or new lines")
    async def filter_gadd(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        if not word_list:
            return await ctx.send("No valid words provided.")
        for word in word_list:
            await db.add_global_filter_word(word)
        await ctx.send(f"Added {len(word_list)} word(s) to the global blocked word list (applies everywhere).")

    @filter_group.command(with_app_command=False, name="gremove", hidden=True, description="[Bot owner] Remove word(s) from the GLOBAL blocked list.")
    @commands.is_owner()
    @app_commands.describe(words="Word(s) to unblock — separate multiple with commas or new lines")
    async def filter_gremove(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        if not word_list:
            return await ctx.send("No valid words provided.")
        for word in word_list:
            await db.remove_global_filter_word(word)
        await ctx.send(f"Removed {len(word_list)} word(s) from the global blocked word list.")


    # ----- stain-style commands: add / remove / list / reset / log / ignore / enable / disable / edit -----

    @filter_group.command(with_app_command=False, name="add", description="add words to the filter list or configure the words filter", extras={"order": 2, "example": "filter add badword, other word", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(words="Word(s) or phrases to block, separated by commas or new lines")
    async def filter_add_words(self, ctx: commands.Context, *, words: str):
        word_list = [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]
        if not word_list:
            return await ctx.send("No valid words provided.")
        for word in word_list:
            await db.add_guild_filter_word(ctx.guild.id, word)

        config = await db.get_filter_config(ctx.guild.id)
        effective_words = await self._words_for(ctx.guild.id, config)
        error = await sync_automod_custom_words(ctx.guild, effective_words)

        msg = f"Added {len(word_list)} word(s) to this server's filter."
        if error:
            msg += f"\n⚠️ Couldn't sync to Discord's native AutoMod: {error}"
        else:
            msg += "\n✅ Synced to Discord's native AutoMod \"Block Custom Words\" rule(s)."
        await ctx.send(msg)

    @filter_group.command(with_app_command=False, name="remove", description="remove words from the filter list", extras={"order": 16, "example": "filter remove badword", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(words="Word(s) to unblock, separated by commas or new lines")
    async def filter_remove_words(self, ctx: commands.Context, *, words: str):
        removed = 0
        for word in [w.strip() for w in re.split(r"[,\n]", words) if w.strip()]:
            removed += await db.remove_guild_filter_word(ctx.guild.id, word)

        config = await db.get_filter_config(ctx.guild.id)
        effective_words = await self._words_for(ctx.guild.id, config)
        error = await sync_automod_custom_words(ctx.guild, effective_words)

        msg = f"Removed {removed} word(s) from this server's filter."
        if error:
            msg += f"\n⚠️ Couldn't sync to Discord's native AutoMod: {error}"
        else:
            msg += "\n✅ Synced to Discord's native AutoMod \"Block Custom Words\" rule(s)."
        await ctx.send(msg)

    @filter_group.command(with_app_command=False, name="list", description="view all filtered words", extras={"order": 17, "example": "filter list", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def filter_list_words(self, ctx: commands.Context):
        words = await db.get_guild_filter_words(ctx.guild.id)
        overrides = await db.get_word_actions(ctx.guild.id)
        config = await db.get_filter_config(ctx.guild.id)
        default = describe_actions(self._cfg(config, "word_action", "timeout"))

        def label(w):
            if w in overrides:
                a, m = overrides[w]
                return f"`{w}` → {describe_actions(a)}" + (f" {m}m" if m else "")
            return f"`{w}`"

        embed = discord.Embed(
            title=f"Filtered words ({len(words)})",
            description=("\n".join(label(w) for w in sorted(words))[:3900] or "No words yet. Add some with `filter add`."),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Default punishment: {default} · change with `filter punish` / `filter wordpunish`")
        await ctx.send(embed=embed)

    @filter_group.command(with_app_command=False, name="reset", description="remove all filtered words at once", extras={"order": 18, "example": "filter reset", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def filter_reset_words(self, ctx: commands.Context):
        n = await db.clear_guild_filter_words(ctx.guild.id)
        await ctx.send(f"🗑️ Removed **{n}** filtered word(s).")

    @filter_group.command(with_app_command=False, name="log", description="set or remove the filter log channel", extras={"order": 20, "example": "filter log #logs", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(channel="Log channel (omit to remove)")
    async def filter_log(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        await db.set_filter_config(ctx.guild.id, log_channel_id=channel.id if channel else None)
        await ctx.send(f"Filter logs → {channel.mention}." if channel else "Filter logging removed.")

    @filter_group.command(with_app_command=False, name="ignore", description="ignore a channel, role, or user from the filters", extras={"order": 21, "example": "filter ignore #staff", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(channel="Channel to ignore", role="Role to ignore", user="User to ignore")
    async def filter_ignore(self, ctx: commands.Context, channel: Optional[discord.abc.GuildChannel] = None,
                            role: Optional[discord.Role] = None, user: Optional[discord.Member] = None):
        targets = [("channel", channel), ("role", role), ("user", user)]
        picked = [(k, t) for k, t in targets if t is not None]
        if not picked:
            return await ctx.send("Give a channel, role or user to ignore (run again to un-ignore).")
        lines = []
        for kind, target in picked:
            now = await db.toggle_filter_exempt(ctx.guild.id, kind, target.id)
            lines.append(f"{target.mention} is now {'ignored' if now else 'filtered again'}.")
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @filter_group.command(with_app_command=False, name="ignored", description="view all channels, roles, and users ignored by the filters", extras={"order": 22, "example": "filter ignored", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def filter_ignored(self, ctx: commands.Context):
        channels, roles = await db.get_filter_exempt(ctx.guild.id)
        users = await db.get_filter_exempt_users(ctx.guild.id)
        embed = discord.Embed(title="Ignored by the filters", color=discord.Color.blurple())
        embed.add_field(name="Channels", value=", ".join(f"<#{i}>" for i in channels) or "none", inline=False)
        embed.add_field(name="Roles", value=", ".join(f"<@&{i}>" for i in roles) or "none", inline=False)
        embed.add_field(name="Users", value=", ".join(f"<@{i}>" for i in users) or "none", inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @filter_group.command(with_app_command=False, name="enable", description="enable a filter module", extras={"order": 14, "example": "filter enable links", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(module="links, invites, caps, spam, crosspost, massmention, emoji, spoilers, newlines or nsfw")
    async def filter_enable(self, ctx: commands.Context, module: str):
        await self._toggle_module(ctx, module, True)

    @filter_group.command(with_app_command=False, name="disable", description="disable a filter module", extras={"order": 15, "example": "filter disable links", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(module="links, invites, caps, spam, crosspost, massmention, emoji, spoilers, newlines or nsfw")
    async def filter_disable(self, ctx: commands.Context, module: str):
        await self._toggle_module(ctx, module, False)

    @filter_group.command(with_app_command=False, name="edit", description="configure filters using the interactive dashboard", extras={"order": 1, "example": "filter edit", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    async def filter_edit(self, ctx: commands.Context):
        view = FilterDashboard(self, ctx.author.id, ctx.guild.id)
        view.message = await ctx.send(embed=await view.embed(), view=view)

    # ----- toggles / settings -----

    @filter_group.command(name="invites", description="configure the invites filter module", extras={"order": 5, "example": "filter invites on", "perms": "Manage Server"})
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

    @filter_group.command(name="spam", description="configure the spam filter module", extras={"order": 7, "example": "filter spam on", "perms": "Manage Server"})
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(state="on or off")
    async def filter_spam(self, ctx: commands.Context, state: str):
        value = self._parse_bool(state)
        if value is None:
            return await ctx.send("Use `on` or `off`.")
        await db.set_filter_config(ctx.guild.id, spam=int(value))
        await ctx.send(f"Spam filter: **{'on' if value else 'off'}**")

    @filter_group.command(with_app_command=False, name="set", hidden=True, description="Change a filter option, e.g. `filter set flood_messages 8`.")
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
        await style.ok(ctx, f"`{option}` set to **{shown}**.")

    @filter_group.group(with_app_command=False, name="exempt", hidden=True, invoke_without_command=True, description="Channels/roles the filter ignores.")
    @commands.has_permissions(manage_guild=True)
    async def filter_exempt(self, ctx: commands.Context):
        await ctx.send("Use `filter exempt channel <#channel>` or `filter exempt role <@role>` (run again to undo).")

    @filter_exempt.command(with_app_command=False, name="channel", description="Toggle a channel (or category) the filter ignores.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(channel="Channel or category to exempt (run again to remove)")
    async def filter_exempt_channel(self, ctx: commands.Context, channel: discord.abc.GuildChannel):
        now_exempt = await db.toggle_filter_exempt(ctx.guild.id, "channel", channel.id)
        await ctx.send(f"{channel.mention} is now **{'exempt from' if now_exempt else 'covered by'}** the filter.")

    @filter_exempt.command(with_app_command=False, name="role", description="Toggle a role the filter ignores.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.describe(role="Role to exempt (run again to remove)")
    async def filter_exempt_role(self, ctx: commands.Context, role: discord.Role):
        now_exempt = await db.toggle_filter_exempt(ctx.guild.id, "role", role.id)
        await ctx.send(f"{role.mention} is now **{'exempt from' if now_exempt else 'covered by'}** the filter.")

    @filter_group.command(with_app_command=False, name="resetconfig", hidden=True, description="Reset spam limits and actions to their defaults.")
    @commands.has_permissions(manage_guild=True)
    async def filter_resetconfig(self, ctx: commands.Context):
        await db.set_filter_config(
            ctx.guild.id,
            flood_messages=SPAM_MESSAGE_COUNT, flood_seconds=SPAM_WINDOW_SECONDS,
            duplicate_count=DUPLICATE_MESSAGE_COUNT, duplicate_seconds=DUPLICATE_WINDOW_SECONDS,
            mention_limit=MASS_MENTION_THRESHOLD, caps_percent=0, emoji_limit=0,
            spam_action="warn", word_action="timeout", invite_action="timeout", timeout_minutes=5,
            match_mode="aggressive", use_global_words=0, gif_scan=1, gif_ocr=1,
        )
        await style.ok(ctx, "Filter limits and actions reset to defaults (blocked words and exemptions were kept).")

    @filter_group.command(with_app_command=False, name="scan", hidden=True, description="Re-check recent messages in this channel against the current filter.")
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
        # This exists to catch messages the bot missed while offline
        # (restart/outage) — NOT to be a perpetual re-scanner. It used to
        # re-run the full word/invite/NSFW/gore check on the same ~50
        # messages per channel every single run, forever, including images
        # that had already been scanned days earlier and already passed.
        # Confirmed live: that repeatedly resubmitted old, clean selfies to
        # the (noisy, especially under the OpenAI fallback) NSFW classifier
        # again and again, and one of those many re-rolls eventually came
        # back a false positive and deleted a days-old benign photo — while
        # also burning a large chunk of the Gemini quota on content that
        # had nothing new to check. Now: only look at messages younger than
        # one loop-interval-plus-margin (i.e. genuinely missed, not
        # history), and never re-check the same message id twice.
        cutoff = discord.utils.utcnow() - datetime.timedelta(minutes=20)
        if len(self._auto_scanned) > 5000:
            for old_id in list(self._auto_scanned)[:2000]:
                del self._auto_scanned[old_id]

        for guild in self.bot.guilds:
            config = await db.get_filter_config(guild.id)
            words = await self._words_for(guild.id, config)
            if not words and not config["invites"]:
                continue  # nothing this guild wants auto-checked

            for channel in guild.text_channels:
                try:
                    async for message in channel.history(limit=50, after=cutoff):
                        if message.id in self._auto_scanned:
                            continue
                        self._auto_scanned[message.id] = True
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
        await self._log_hit(message, reason)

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
        if not GEMINI_API_KEY or not GEMINI_SCAN_ENABLED:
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
            return await self._ocr_bytes(image_bytes, mime)
        except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException):
            return ""
        except Exception:
            return ""

    async def _ocr_bytes(self, image_bytes: bytes, mime: str) -> str:
        """Run Gemini OCR/classification on raw image bytes."""
        return await self._ocr_multi([(image_bytes, mime)])

    async def _ocr_multi(self, items: list[tuple[bytes, str]]) -> str:
        """Classify + OCR one image, several frames of one animation, or a short video.

        Returns 'CATEGORY=<...>; TEXT=<...>' or '' when nothing could be read.
        If Gemini itself refuses to look at the content for safety reasons, that is
        treated as flagged (OTHER_BLOCKED) instead of silently passing it.
        """
        items = [(b, m) for b, m in items if b]
        if not GEMINI_API_KEY or not GEMINI_SCAN_ENABLED or not items:
            return ""
        try:
            what = "image" if len(items) == 1 else "set of frames from one animation"
            prompt = (
                f"Analyze this uploaded {what} for server content moderation. "
                "First read any clearly visible text (captions, subtitles, signs), then classify the visual "
                "content. Return ONLY one line in this exact format: "
                "CATEGORY=<NONE|NUDITY|SEXUAL|GORE|BLOOD|GRAPHIC_VIOLENCE|OTHER_BLOCKED>; "
                "TEXT=<visible text>. "
                "Use NUDITY for exposed genitals, breasts or buttocks, SEXUAL for explicit sexual "
                "acts or pornographic imagery, GORE for graphic injury/body trauma, "
                "BLOOD for prominent blood, and GRAPHIC_VIOLENCE for graphic violent "
                "imagery. Use NONE when none of these are present. Do not infer or "
                "guess; only classify what is visibly present. If there is no readable "
                "text, use an empty TEXT value."
            )
            parts = [{"text": prompt}]
            for data, mime in items:
                parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}})

            payload = {
                "contents": [{"parts": parts}],
                "generationConfig": {"temperature": 0, "maxOutputTokens": 1024},
                "safetySettings": [
                    {"category": c, "threshold": "BLOCK_NONE"}
                    for c in ("HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
                              "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")
                ],
            }
            timeout = aiohttp.ClientTimeout(total=IMAGE_OCR_TIMEOUT * 2)
            candidates_models = [self._gemini_model] if getattr(self, "_gemini_model", None) else []
            for m in (GEMINI_MODEL, *GEMINI_FALLBACK_MODELS):
                if m not in candidates_models:
                    candidates_models.append(m)
            data = None
            attempted = []
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for model in candidates_models:
                    url = (
                        f"https://generativelanguage.googleapis.com/v1beta/models/"
                        f"{urllib.parse.quote(model, safe='')}:generateContent"
                        f"?key={urllib.parse.quote(GEMINI_API_KEY, safe='')}"
                    )
                    # Only retry 503 (transient server overload) on the same model —
                    # 429 here has consistently meant genuine quota exhaustion
                    # (confirmed live: the same "exceeded your current quota" error
                    # on every model, every single call, for hours), which a 1.5s
                    # sleep never clears. Retrying 429 just added dead time to every
                    # single scan before it could even reach the OpenAI fallback.
                    status = None
                    err_body = ""
                    for attempt in range(2):
                        async with session.post(url, json=payload) as response:
                            status = response.status
                            if status == 503 and attempt == 0:
                                err_body = (await response.text())[:300].replace(GEMINI_API_KEY, "***")
                                await asyncio.sleep(1.5)
                                continue
                            if status in (404, 429, 503):
                                err_body = (await response.text())[:300].replace(GEMINI_API_KEY, "***")
                                break
                            if status >= 400:
                                body = (await response.text())[:200].replace(GEMINI_API_KEY, "***")
                                _log.warning("Gemini scan failed: HTTP %s %s", status, body)
                                return ""
                            data = await response.json(content_type=None)
                            break
                    if data is not None:
                        if self._gemini_model != model:
                            self._gemini_model = model
                            _log.warning("Gemini scanning is using model %s", model)
                        break
                    # retired model / still out of quota / overloaded after the retry: try the next model
                    attempted.append(f"{model}={status}")
                    _log.warning("Gemini model %s unavailable (HTTP %s), trying the next one — body: %s", model, status, err_body)
            if data is None:
                _log.error(
                    "Gemini scan could not complete — every model failed (%s). "
                    "Trying the OpenAI moderation fallback.",
                    ", ".join(attempted) or "no candidates",
                )
                fallback = await self._openai_moderate(items)
                if fallback is not None:
                    return fallback
                _log.error("OpenAI moderation fallback also failed/unavailable — this content was NOT classified and will pass through unscanned.")
                return "SCAN_FAILED"

            block = (data.get("promptFeedback") or {}).get("blockReason")
            if block:
                _log.warning("Gemini refused to view content (%s) — treating as flagged", block)
                return "CATEGORY=OTHER_BLOCKED; TEXT="
            candidates = data.get("candidates") or []
            if not candidates:
                _log.error("Gemini scan returned no candidates — trying the OpenAI moderation fallback")
                fallback = await self._openai_moderate(items)
                return fallback if fallback is not None else "SCAN_FAILED"
            cand = candidates[0]
            if cand.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "IMAGE_SAFETY") and not (cand.get("content") or {}).get("parts"):
                _log.warning("Gemini withheld an answer (%s) — treating as flagged", cand.get("finishReason"))
                return "CATEGORY=OTHER_BLOCKED; TEXT="
            out = " ".join(
                str(part.get("text", "")) for part in (cand.get("content", {}).get("parts") or [])
                if isinstance(part, dict) and part.get("text")
            ).strip()
            return out
        except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException) as e:
            _log.error("Gemini scan error (%r) — trying the OpenAI moderation fallback", e)
            fallback = await self._openai_moderate(items)
            return fallback if fallback is not None else "SCAN_FAILED"
        except Exception:
            _log.exception("Gemini scan crashed — trying the OpenAI moderation fallback")
            fallback = await self._openai_moderate(items)
            return fallback if fallback is not None else "SCAN_FAILED"

    async def _openai_moderate(self, items: list[tuple[bytes, str]]) -> Optional[str]:
        """Fallback classifier used only once Gemini has completely failed (every
        model exhausted, no candidates, or a hard error) — OpenAI's moderation
        endpoint is free to use and has its own separate quota from Gemini, so
        it's a real second opinion rather than hitting the same wall twice.
        Image-only (no video support there), and classification-only (no OCR,
        so TEXT is always empty). Returns the same 'CATEGORY=...; TEXT=' shape
        _ocr_multi's Gemini path uses, or None if it can't help (no key, no
        image items, or the call itself failed) so the caller falls back to
        the SCAN_FAILED sentinel."""
        # The moderation endpoint only accepts ONE image per request ("Number of
        # images exceeds maximum of 1" — found live in production logs), unlike
        # Gemini which takes a whole batch in one call. So this fires one request
        # per image instead, capped and rate-limited so a 60-frame GIF chunk
        # doesn't turn into 20 requests.
        image_items = [(b, m) for b, m in items if m.startswith("image/")][:6]
        if not OPENAI_API_KEY or not OPENAI_FALLBACK_ENABLED or not image_items:
            return None

        async def classify_one(data: bytes, mime: str, session: aiohttp.ClientSession) -> Optional[dict]:
            url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
            try:
                async with session.post(
                    OPENAI_MODERATION_URL,
                    headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
                    json={"model": "omni-moderation-latest", "input": [{"type": "image_url", "image_url": {"url": url}}]},
                ) as response:
                    if response.status != 200:
                        body = (await response.text())[:300].replace(OPENAI_API_KEY, "***")
                        _log.warning("OpenAI moderation fallback failed: HTTP %s %s", response.status, body)
                        return None
                    return await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                _log.warning("OpenAI moderation fallback error: %r", e)
                return None
            except Exception:
                _log.exception("OpenAI moderation fallback crashed")
                return None

        sem = asyncio.Semaphore(2)

        async def bound_classify(data: bytes, mime: str, session: aiohttp.ClientSession) -> Optional[dict]:
            async with sem:
                return await classify_one(data, mime, session)

        timeout = aiohttp.ClientTimeout(total=IMAGE_OCR_TIMEOUT * 2)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            responses = await asyncio.gather(*(bound_classify(d, m, session) for d, m in image_items))

        if all(r is None for r in responses):
            return None  # every request failed outright — let the caller fall back to SCAN_FAILED

        best_cat, best_score = None, -1.0
        for resp in responses:
            if not resp:
                continue
            for r in resp.get("results") or []:
                scores = r.get("category_scores") or {}
                categories = r.get("categories") or {}
                _log.warning(
                    "OpenAI raw scores — sexual=%.4f sexual/minors=%.4f violence=%.4f "
                    "violence/graphic=%.4f self-harm=%.4f self-harm/intent=%.4f",
                    scores.get("sexual", 0), scores.get("sexual/minors", 0),
                    scores.get("violence", 0), scores.get("violence/graphic", 0),
                    scores.get("self-harm", 0), scores.get("self-harm/intent", 0),
                )
                for cat, is_flagged in categories.items():
                    if cat not in ALLOWED_OPENAI_CATEGORIES:
                        continue  # out of scope per user's instructions — only gore/cutting/bleeding, actual suicide, and nudity
                    if is_flagged and scores.get(cat, 0) > best_score:
                        best_cat, best_score = cat, scores.get(cat, 0)
                # OpenAI's own threshold for the sexual categories can miss
                # borderline/close-up nudity — apply a lower custom bar on
                # top of it for just those two categories (gore/violence/etc
                # are already catching things correctly at OpenAI's default).
                for cat in ("sexual", "sexual/minors"):
                    score = scores.get(cat, 0)
                    if score >= SEXUAL_SCORE_THRESHOLD and score > best_score:
                        best_cat, best_score = cat, score
        if best_cat is None:
            _log.warning("OpenAI moderation fallback succeeded: nothing flagged")
            return "CATEGORY=NONE; TEXT="
        mapped = OPENAI_CATEGORY_MAP.get(best_cat, "OTHER_BLOCKED")
        _log.warning("OpenAI moderation fallback flagged content as %s (openai category: %s)", mapped, best_cat)
        return f"CATEGORY={mapped}; TEXT="

    async def _check_image_attachments(
        self, message: discord.Message, filter_words: list[str], mode: str = "aggressive", nsfw: bool = False,
        skip_gifs: bool = False,
    ) -> tuple[str, str] | None:
        """OCR image attachments: blocked words via the bypass-resistant matcher, and
        (optionally) nudity/gore. Returns ('word', w) / ('nsfw', category) / None."""
        if not message.attachments or not GEMINI_API_KEY or not GEMINI_SCAN_ENABLED or not (filter_words or nsfw):
            return None

        scan_failed = False
        for attachment in message.attachments:
            if skip_gifs and (attachment.filename.lower().endswith(".gif") or (attachment.content_type or "") == "image/gif"):
                continue  # GIFs were already scanned frame-by-frame
            extracted = await self._ocr_attachment(attachment)
            if not extracted:
                continue
            if extracted == "SCAN_FAILED":
                scan_failed = True
                continue

            category_match = re.search(r"CATEGORY\s*=\s*([A-Z_]+)", extracted, re.IGNORECASE)
            if nsfw and category_match and category_match.group(1).upper() in self.NSFW_CATEGORIES:
                return "nsfw", category_match.group(1).upper()

            if filter_words:
                text_match = re.search(r"TEXT\s*=\s*(.*)$", extracted, re.IGNORECASE | re.DOTALL)
                visible_text = text_match.group(1).strip() if text_match else extracted
                matched = find_filter_match(visible_text, filter_words, mode)
                if matched:
                    return "word", matched

        if scan_failed and nsfw:
            await self._log_scan_failure(message, "image")
        return None

    GIF_HOSTS = ("tenor.com", "giphy.com", "imgur.com", "gfycat.com", "klipy.com", "media.discordapp.net", "cdn.discordapp.com")

    @staticmethod
    def _slug_text(url: str) -> str:
        """Turn a GIF link into searchable words: /view/bad-word-gif-123 -> 'bad word gif'."""
        try:
            path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
        except Exception:
            return ""
        return re.sub(r"[-_+/.]+", " ", path)

    MAX_SCAN_FRAMES = 60
    # Fewer, bigger chunks at lower concurrency — the old 12/4 combo could fire up to
    # 20 near-simultaneous Gemini requests for a single GIF (5 chunks x up to 4 model
    # fallbacks each), which was enough on its own to trip per-minute rate limits and
    # make the whole scan fail open. 20/2 covers the same 60 frames in 3 chunks.
    FRAMES_PER_REQUEST = 20

    async def _gif_frames(self, data: bytes) -> list[bytes]:
        """Every frame of a GIF/MP4 (downscaled), evenly thinned to MAX_SCAN_FRAMES if it has more."""
        import shutil
        import tempfile
        if not shutil.which("ffmpeg"):
            return []
        frames: list[bytes] = []
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.bin")
            with open(src, "wb") as f:
                f.write(data)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-v", "error", "-i", src, "-vf", "scale='min(448,iw)':-2",
                "-vsync", "0", "-frames:v", "600", "-q:v", "4", os.path.join(tmp, "f%04d.jpg"),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=40)
            except asyncio.TimeoutError:
                proc.kill()
                return []
            names = sorted(n for n in os.listdir(tmp) if n.startswith("f") and n.endswith(".jpg"))
            if len(names) > self.MAX_SCAN_FRAMES:
                step = len(names) / self.MAX_SCAN_FRAMES
                names = [names[int(i * step)] for i in range(self.MAX_SCAN_FRAMES)]
            for n in names:
                with open(os.path.join(tmp, n), "rb") as f:
                    frames.append(f.read())
        return frames

    async def _scan_frames(self, frames: list[bytes]) -> list[str]:
        """Classify all frames, FRAMES_PER_REQUEST at a time, a few requests in parallel."""
        chunks = [frames[i:i + self.FRAMES_PER_REQUEST] for i in range(0, len(frames), self.FRAMES_PER_REQUEST)]
        sem = asyncio.Semaphore(2)

        async def one(chunk):
            async with sem:
                return await self._ocr_multi([(f, "image/jpeg") for f in chunk])

        return [r for r in await asyncio.gather(*(one(c) for c in chunks)) if r]

    async def _download(self, url: str) -> bytes:
        try:
            timeout = aiohttp.ClientTimeout(total=12)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as r:
                    if r.status != 200:
                        return b""
                    data = await r.content.read(MAX_IMAGE_BYTES + 1)
                    return data if len(data) <= MAX_IMAGE_BYTES else b""
        except Exception:
            return b""

    NSFW_CATEGORIES = {"NUDITY", "SEXUAL", "GORE", "BLOOD", "GRAPHIC_VIOLENCE", "OTHER_BLOCKED"}

    async def _check_gifs(self, message: discord.Message, words: list[str], mode: str,
                          use_ocr: bool, nsfw: bool = False) -> tuple[str, str] | None:
        """Returns ('word', matched_word) or ('nsfw', category) or None."""
        texts: list[str] = []
        sources: list[tuple[str, str]] = []  # (kind, url) with kind in video / gif / image

        for a in message.attachments:
            if a.filename.lower().endswith(".gif") or (a.content_type or "").lower() == "image/gif":
                texts.append(re.sub(r"[-_.]+", " ", a.filename))
                if getattr(a, "description", None):
                    texts.append(a.description)
                sources.append(("gif", a.url))

        for e in message.embeds:
            is_gif = e.type == "gifv" or any(h in (e.url or "") for h in ("tenor.com", "giphy.com", "klipy.com", "gfycat.com")) \
                or (e.url or "").lower().split("?")[0].endswith(".gif")
            if not is_gif:
                continue
            for part in (e.title, e.description, e.author.name if e.author else None):
                if part:
                    texts.append(part)
            video = getattr(e.video, "url", None)
            thumb = getattr(e.thumbnail, "url", None) or getattr(e.image, "url", None)
            for u in (e.url, thumb, video):
                if u:
                    texts.append(self._slug_text(u))
            if video:
                sources.append(("video", video))      # the real moving picture (mp4)
            elif thumb:
                sources.append(("gif" if ".gif" in thumb.lower() else "image", thumb))

        for u in re.findall(r"https?://\S+", message.content or ""):
            if any(h in u.lower() for h in self.GIF_HOSTS):
                texts.append(self._slug_text(u))

        if words:
            for t in texts:
                hit = find_filter_match(t, words, mode)
                if hit:
                    return "word", hit

        if not (GEMINI_API_KEY and GEMINI_SCAN_ENABLED and sources and (nsfw or (use_ocr and words))):
            return None

        scan_failed = False
        for kind, url in sources[:2]:
            data = await self._download(url)
            if not data:
                _log.warning("GIF scan: could not download %s", url.split("?")[0][:120])
                continue
            if kind == "video" or data[4:8] == b"ftyp" or data[:3] == b"GIF":
                frames = await self._gif_frames(data)
                if frames:
                    outs = await self._scan_frames(frames)
                elif kind == "video" or data[4:8] == b"ftyp":
                    outs = [await self._ocr_multi([(data, "video/mp4")])]  # no ffmpeg: let Gemini sample it
                else:
                    outs = []
            else:
                outs = [await self._ocr_multi([(data, "image/jpeg" if data[:2] == b"\xff\xd8" else "image/png")])]
            for out in outs:
                if not out:
                    continue
                if out == "SCAN_FAILED":
                    scan_failed = True
                    continue
                cat = re.search(r"CATEGORY\s*=\s*([A-Z_]+)", out, re.IGNORECASE)
                if nsfw and cat and cat.group(1).upper() in self.NSFW_CATEGORIES:
                    return "nsfw", cat.group(1).upper()
                if use_ocr and words:
                    m = re.search(r"TEXT\s*=\s*(.*)$", out, re.IGNORECASE | re.DOTALL)
                    hit = find_filter_match((m.group(1) if m else out).strip(), words, mode)
                    if hit:
                        return "word", hit
        if scan_failed and nsfw:
            await self._log_scan_failure(message, "GIF/video")
        return None

    async def _check_message(self, message: discord.Message) -> bool:
        """Runs the word-filter and invite-filter checks on a message
        (used for new messages, edited messages, and ,filter scan).
        Returns True if the message was actioned."""
        if message.author.bot or message.guild is None:
            return False
        config = await db.get_filter_config(message.guild.id)
        if isinstance(message.author, discord.Member) and message.author.guild_permissions.manage_messages \
                and not self._cfg(config, "scan_staff", 0):
            return False  # don't filter staff (turn on `filter set scan_staff on` to test with your own account)
        # Image-only messages have no message.content, so do not return early.
        # We still need to inspect their attachments for OCR.
        if await self._is_exempt(message):
            return False

        words = await self._words_for(message.guild.id, config)
        mode = self._cfg(config, "match_mode", "aggressive")
        action = self._cfg(config, "word_action", "timeout")
        minutes = self._cfg(config, "timeout_minutes", WORD_TIMEOUT_MINUTES)

        overrides = await db.get_word_actions(message.guild.id)

        def punish_for(word: str | None):
            if word and word in overrides:
                a, m = overrides[word]
                return a, (m or minutes)
            return action, minutes

        # Check normal text first.
        matched = find_filter_match(message.content, words, mode) if message.content and words else None
        if matched:
            a, m = punish_for(matched)
            await self._apply_action(message, "using a blocked word", a, m)
            return True

        # GIFs: names/titles/tags/link slugs, then the actual frames (words + nudity).
        if self._cfg(config, "gif_scan", 1):
            nsfw_on = bool(self._cfg(config, "gif_nsfw", 1))
            if words or nsfw_on:
                gif = await self._check_gifs(message, words, mode, bool(self._cfg(config, "gif_ocr", 1)), nsfw_on)
                if gif and gif[0] == "word":
                    a, m = punish_for(gif[1])
                    await self._apply_action(message, "a blocked word in a GIF", a, m)
                    return True
                if gif and gif[0] == "nsfw":
                    await self._apply_action(message, "explicit content in a GIF", self._cfg(config, "nsfw_action", "delete"), minutes)
                    return True

        # Then inspect image attachments. This catches blocked words rendered
        # inside screenshots, memes, photos, GIFs, etc. when OCR can read them.
        image_match = await self._check_image_attachments(
            message, words, mode, bool(self._cfg(config, "gif_nsfw", 1)), bool(self._cfg(config, "gif_scan", 1)))
        if image_match and image_match[0] == "word":
            a, m = punish_for(image_match[1])
            await self._apply_action(message, "a blocked word in an image", a, m)
            return True
        if image_match and image_match[0] == "nsfw":
            await self._apply_action(message, "explicit content in an image", self._cfg(config, "nsfw_action", "delete"), minutes)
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

        cfg = await db.get_filter_config(message.guild.id)
        if not (isinstance(message.author, discord.Member) and message.author.guild_permissions.manage_messages) \
                and not await self._is_exempt(message):
            if await self._check_modules(message, cfg):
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

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        """GIF links get their embed (title/tags) a moment after posting, which arrives
        as an embed-only update. Re-check so those GIFs are scanned too."""
        if payload.guild_id is None or not payload.data.get("embeds"):
            return
        cached = payload.cached_message
        if cached is not None and cached.content != payload.data.get("content", cached.content):
            return  # content edits are handled by on_message_edit
        channel = self.bot.get_channel(payload.channel_id)
        if channel is None or not hasattr(channel, "fetch_message"):
            return
        try:
            msg = await channel.fetch_message(payload.message_id)  # fresh copy has the new embeds
        except discord.HTTPException:
            return
        if msg.author.bot or msg.guild is None:
            return
        await self._check_message(msg)


async def setup(bot: commands.Bot):
    cog = Filter(bot)
    await bot.add_cog(cog)
    cog.attach_modules()
