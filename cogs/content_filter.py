import asyncio
import base64
import datetime
import json
import logging
import os
import tempfile
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from database import db
from cogs import style

_log = logging.getLogger("bleedclone")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
GEMINI_UPLOAD_URL = f"https://generativelanguage.googleapis.com/upload/v1beta/files?key={GEMINI_API_KEY}"
GEMINI_FILES_URL = "https://generativelanguage.googleapis.com/v1beta"

# Gemini's inline (base64-in-request) upload limit is ~20MB — anything under
# this goes straight in the request. Anything bigger (a lot of "gore video"
# reposts are well over 20MB) gets uploaded through Gemini's File API instead,
# up to MAX_FILE_BYTES, so large attachments still get scanned instead of
# silently skipped.
MAX_INLINE_BYTES = 19 * 1024 * 1024
MAX_FILE_BYTES = 100 * 1024 * 1024

CLASSIFY_PROMPT = (
    "You are a content moderation classifier for a Discord server. Look at this "
    "image or video and determine if it contains any of the following: graphic "
    "violence or gore, blood, nudity (partial or full), pornography or explicit "
    "sexual content, sexually suggestive content involving minors (always flag "
    "this regardless of context), or other content that would violate Discord's "
    "Terms of Service (e.g. content promoting self-harm, illegal content, or "
    "extreme real-world violence). Err on the side of flagging borderline nudity. "
    "If this is a video: it may start completely normal/safe and then cut or "
    "transition to violating content partway through, near the end, or only for "
    "a brief moment — a bait-and-switch is a common way people try to sneak this "
    "past a filter. Watch and consider the ENTIRE video from start to finish, "
    "not just the first few seconds or the thumbnail-like opening shot. Flag it "
    "if ANY portion at ANY point in the timeline violates the policy above, even "
    "if the rest of the video is completely fine. "
    "Respond ONLY with compact JSON in this exact shape, nothing else: "
    '{"flagged": true or false, "category": "gore" or "nudity" or "pornography" or "other_violation" or "none", '
    '"reason": "brief reason, including roughly when in the video (start/middle/end) the violation occurs, if any"}'
)


class ContentFilter(commands.Cog):
    """Scans uploaded images/videos with the Gemini API and removes anything
    flagged as gore, pornography, or a Discord ToS violation."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None
        # (message_id, url) pairs already scanned, so repeated edits to the
        # same message (embed resolving, then further edits) don't re-burn a
        # Gemini call on media already cleared or already flagged.
        self._scanned: dict = {}

    async def cog_load(self):
        self.session = aiohttp.ClientSession()

    async def cog_unload(self):
        if self.session:
            await self.session.close()

    @commands.hybrid_group(name="contentfilter", aliases=["cf"], invoke_without_command=True)
    @commands.has_permissions(manage_guild=True)
    async def contentfilter(self, ctx: commands.Context):
        row = await db.get_guild_config(ctx.guild.id)
        embed = discord.Embed(title="Content Filter (Gemini)", color=discord.Color.blurple())
        embed.add_field(name="Enabled", value="✅" if row["content_filter_enabled"] else "❌")
        embed.add_field(name="Action", value=row["content_filter_action"] or "delete")
        embed.add_field(
            name="Log channel",
            value=f"<#{row['content_filter_log_channel_id']}>" if row["content_filter_log_channel_id"] else "None",
        )
        if not GEMINI_API_KEY:
            embed.add_field(name="⚠️ Warning", value="No `GEMINI_API_KEY` set in the bot's environment — this won't work yet.", inline=False)
        await ctx.send(embed=embed)

    @contentfilter.command(name="enable")
    async def contentfilter_enable(self, ctx: commands.Context):
        await db.set_guild_config(ctx.guild.id, content_filter_enabled=1)
        await style.ok(ctx, "Content filter enabled.")

    @contentfilter.command(name="disable")
    async def contentfilter_disable(self, ctx: commands.Context):
        await db.set_guild_config(ctx.guild.id, content_filter_enabled=0)
        await ctx.send("Content filter disabled.")

    @contentfilter.command(name="logs")
    @app_commands.describe(channel="Channel to log flagged content in")
    async def contentfilter_logs(self, ctx: commands.Context, channel: discord.TextChannel):
        await db.set_guild_config(ctx.guild.id, content_filter_log_channel_id=channel.id)
        await ctx.send(f"Flagged content will be logged in {channel.mention}.")

    @contentfilter.command(name="action")
    @app_commands.describe(action="What to do when content is flagged: delete, warn, timeout, or ban")
    async def contentfilter_action(self, ctx: commands.Context, action: str):
        action = action.lower()
        if action not in ("delete", "warn", "timeout", "ban"):
            return await ctx.send("Action must be one of: delete, warn, timeout, ban")
        await db.set_guild_config(ctx.guild.id, content_filter_action=action)
        await ctx.send(f"Action on flagged content set to **{action}**.")

    async def _upload_to_gemini_file(self, data: bytes, mime_type: str):
        """Upload media too big for an inline request to Gemini's File API and
        wait for it to finish processing. Returns (file_uri, file_name) or
        None on any failure."""
        try:
            async with self.session.post(
                GEMINI_UPLOAD_URL,
                headers={
                    "X-Goog-Upload-Protocol": "resumable",
                    "X-Goog-Upload-Command": "start",
                    "X-Goog-Upload-Header-Content-Length": str(len(data)),
                    "X-Goog-Upload-Header-Content-Type": mime_type,
                    "Content-Type": "application/json",
                },
                json={"file": {"display_name": "scan"}},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                upload_url = resp.headers.get("X-Goog-Upload-URL")
                if resp.status >= 300 or not upload_url:
                    return None
        except Exception:
            _log.warning("content filter: Gemini file upload (start) failed", exc_info=True)
            return None

        try:
            async with self.session.post(
                upload_url,
                headers={
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                    "Content-Length": str(len(data)),
                },
                data=data,
                timeout=aiohttp.ClientTimeout(total=180),
            ) as resp:
                if resp.status != 200:
                    return None
                file_info = (await resp.json()).get("file", {})
        except Exception:
            _log.warning("content filter: Gemini file upload (data) failed", exc_info=True)
            return None

        name = file_info.get("name")
        uri = file_info.get("uri")
        state = file_info.get("state")
        if not name or not uri:
            return None

        # Videos need server-side processing before they can be referenced —
        # poll until ACTIVE (or give up after ~60s).
        for _ in range(20):
            if state == "ACTIVE":
                return uri, name
            if state == "FAILED":
                return None
            await asyncio.sleep(3)
            try:
                async with self.session.get(
                    f"{GEMINI_FILES_URL}/{name}?key={GEMINI_API_KEY}",
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        return None
                    info = await resp.json()
                    state = info.get("state")
                    uri = info.get("uri", uri)
            except Exception:
                return None
        return None  # never became ACTIVE in time

    async def _delete_gemini_file(self, name: str):
        try:
            await self.session.delete(
                f"{GEMINI_FILES_URL}/{name}?key={GEMINI_API_KEY}",
                timeout=aiohttp.ClientTimeout(total=15),
            )
        except Exception:
            pass

    async def _gif_to_mp4(self, data: bytes) -> Optional[bytes]:
        """Gemini's API does not accept image/gif as an input MIME type at all
        (supported images are png/jpeg/webp/heic/heif; gif isn't a supported
        video type either) — a gif was just being silently rejected by Gemini
        (non-200 response) and treated as "not flagged". Re-encode it to a
        real mp4 with ffmpeg so it can go through the normal video path
        instead, including the full-timeline / bait-and-switch check."""
        with tempfile.TemporaryDirectory() as tmp:
            in_path = os.path.join(tmp, "in.gif")
            out_path = os.path.join(tmp, "out.mp4")
            with open(in_path, "wb") as f:
                f.write(data)
            try:
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-i", in_path,
                    "-movflags", "+faststart",
                    "-pix_fmt", "yuv420p",
                    "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    out_path,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=30)
            except (OSError, asyncio.TimeoutError):
                _log.warning("content filter: gif->mp4 conversion failed", exc_info=True)
                return None
            if proc.returncode != 0 or not os.path.exists(out_path):
                return None
            with open(out_path, "rb") as f:
                return f.read()

    async def _classify(self, url: str, mime_type: str):
        try:
            async with self.session.get(url) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
        except Exception:
            return None

        if mime_type == "image/gif":
            converted = await self._gif_to_mp4(data)
            if not converted:
                return None  # couldn't convert — skipped, not flagged
            data = converted
            mime_type = "video/mp4"

        if len(data) > MAX_FILE_BYTES:
            return None  # too large to scan at all — skipped, not flagged

        file_name = None
        if len(data) <= MAX_INLINE_BYTES:
            media_part = {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(data).decode()}}
        else:
            uploaded = await self._upload_to_gemini_file(data, mime_type)
            if not uploaded:
                return None  # couldn't upload/process in time — skipped, not flagged
            file_uri, file_name = uploaded
            media_part = {"file_data": {"mime_type": mime_type, "file_uri": file_uri}}

        if mime_type.startswith("video/"):
            # Gemini samples video at 1 frame/sec by default. Bump that to 2/sec
            # so a quick cut to bad content partway through a short clip (the
            # "starts normal, switches partway" trick) isn't more likely to land
            # between sampled frames.
            media_part["video_metadata"] = {"fps": 2}

        payload = {
            "contents": [{
                "parts": [
                    {"text": CLASSIFY_PROMPT},
                    media_part,
                ]
            }],
            "generationConfig": {"response_mime_type": "application/json"},
        }
        try:
            async with self.session.post(
                f"{GEMINI_URL}?key={GEMINI_API_KEY}",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp:
                if resp.status != 200:
                    return None
                result = await resp.json()
        except Exception:
            return None
        finally:
            if file_name:
                await self._delete_gemini_file(file_name)

        try:
            text = result["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)
        except (KeyError, IndexError, json.JSONDecodeError):
            return None

    def _scan_targets(self, message: discord.Message):
        """Everything in this message worth running through the classifier:
        real attachments, PLUS gif/image link embeds (pasted Tenor/Giphy
        links and Discord's own GIF picker post as an embed, not an
        attachment, so attachments alone were missing most gifs people
        actually send)."""
        for attachment in message.attachments:
            content_type = attachment.content_type or ""
            if not content_type:
                name = (attachment.filename or "").lower()
                if name.endswith(".gif"):
                    content_type = "image/gif"
                elif name.endswith((".png", ".jpg", ".jpeg", ".webp")):
                    content_type = "image/" + ("jpeg" if name.endswith((".jpg", ".jpeg")) else name.rsplit(".", 1)[-1])
                elif name.endswith((".mp4", ".mov", ".webm")):
                    content_type = "video/" + name.rsplit(".", 1)[-1]
            if content_type.startswith("image/") or content_type.startswith("video/"):
                yield attachment.url, content_type

        for embed in message.embeds:
            if embed.video and embed.video.url:
                # Tenor "gifv" embeds and most other video-ish link previews —
                # Discord/Tenor already serve these as an actual mp4.
                yield embed.video.url, "video/mp4"
            elif embed.image and embed.image.url:
                url = embed.image.url
                mime = "image/gif" if url.lower().split("?")[0].endswith(".gif") else "image/png"
                yield url, mime

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        await self._scan_message(message)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        # Discord resolves a pasted link's embed (e.g. a Tenor/Giphy gif URL)
        # asynchronously, arriving as a message-edit shortly after the
        # original send — not on the initial on_message at all. Without this,
        # a pasted gif link's embed was never scanned.
        if not before.embeds and after.embeds:
            await self._scan_message(after)

    async def _scan_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or not GEMINI_API_KEY:
            return
        if not message.attachments and not message.embeds:
            return

        row = await db.get_guild_config(message.guild.id)
        if not row["content_filter_enabled"]:
            return

        for target_url, mime_type in self._scan_targets(message):
            key = (message.id, target_url)
            if key in self._scanned:
                continue
            self._scanned[key] = True
            if len(self._scanned) > 2000:
                for old_key in list(self._scanned)[:500]:
                    del self._scanned[old_key]

            result = await self._classify(target_url, mime_type)
            if result and result.get("flagged"):
                await self._take_action(message, row, result)
                break

    async def _take_action(self, message: discord.Message, row, result: dict):
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        action = row["content_filter_action"] or "delete"
        member = message.author
        category = result.get("category", "unknown")
        reason = result.get("reason", "Flagged by content filter")

        if action == "warn" and isinstance(member, discord.Member):
            await db.add_warning(message.guild.id, member.id, self.bot.user.id, f"Content filter: {reason}")
        elif action == "timeout" and isinstance(member, discord.Member):
            try:
                await member.timeout(datetime.timedelta(hours=1), reason=f"Content filter: {reason}")
            except discord.HTTPException:
                pass
        elif action == "ban" and isinstance(member, discord.Member):
            try:
                await message.guild.ban(member, reason=f"Content filter: {reason}")
            except discord.HTTPException:
                pass

        if row["content_filter_log_channel_id"]:
            channel = message.guild.get_channel(row["content_filter_log_channel_id"])
            if channel:
                embed = discord.Embed(
                    title="🚫 Content Filter Triggered",
                    description=(
                        f"**User:** {member.mention}\n**Category:** {category}\n"
                        f"**Reason:** {reason}\n**Action taken:** {action}"
                    ),
                    color=discord.Color.red(),
                )
                try:
                    await channel.send(embed=embed)
                except discord.HTTPException:
                    pass


async def setup(bot: commands.Bot):
    await bot.add_cog(ContentFilter(bot))
