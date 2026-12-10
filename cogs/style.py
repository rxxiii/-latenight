"""
Shared response style used across every cog, so commands look like one
consistent bot instead of each cog doing its own thing.

House rules:
- One embed, one accent color, one short plain-English sentence.
- At most ONE emoji per message (or none) — never stack several.
- Bold only the thing that matters (a name, a role, a number), never a
  whole sentence.
- No "Successfully ..." filler — just state what happened.
"""

import discord

from database import db

COLOR_OK = discord.Color.blurple()
COLOR_SUCCESS = discord.Color.green()
COLOR_WARN = discord.Color.gold()
COLOR_DANGER = discord.Color.red()


def no_pings() -> discord.AllowedMentions:
    return discord.AllowedMentions.none()


def _parse_hex_color(value):
    if not value:
        return None
    text = str(value).strip().lstrip("#")
    if text.lower() in ("reset", ""):
        return None
    try:
        return discord.Color(int(text, 16))
    except (ValueError, TypeError):
        return None


async def guild_color(guild_id: int, fallback: discord.Color = COLOR_OK) -> discord.Color:
    try:
        row = await db.get_guild_config(guild_id)
    except Exception:
        return fallback
    parsed = _parse_hex_color(row["embed_color"]) if row else None
    return parsed or fallback


async def send(ctx, text: str, color: discord.Color = None, **kwargs):
    """A plain, single-sentence embed in the guild's accent color (or the
    given fallback). Extra kwargs (e.g. delete_after) are forwarded to
    ctx.send; allowed_mentions defaults to no pings unless overridden."""
    resolved = await guild_color(ctx.guild.id, color or COLOR_OK) if ctx.guild else (color or COLOR_OK)
    embed = discord.Embed(description=text, color=resolved)
    kwargs.setdefault("allowed_mentions", no_pings())
    return await ctx.send(embed=embed, **kwargs)


async def ok(ctx, text: str, **kwargs):
    return await send(ctx, text, COLOR_SUCCESS, **kwargs)


async def err(ctx, text: str, **kwargs):
    embed = discord.Embed(description=f"❌ {text}", color=COLOR_DANGER)
    kwargs.setdefault("allowed_mentions", no_pings())
    return await ctx.send(embed=embed, **kwargs)


async def warn(ctx, text: str):
    await send(ctx, text, COLOR_WARN)
