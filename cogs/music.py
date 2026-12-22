import asyncio
import shutil
import base64
import os
import re
import time
from collections import OrderedDict

import aiohttp
import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")

SPOTIFY_TRACK_RE = re.compile(r"open\.spotify\.com/track/([a-zA-Z0-9]+)")
SPOTIFY_PLAYLIST_RE = re.compile(r"open\.spotify\.com/playlist/([a-zA-Z0-9]+)")
SPOTIFY_ALBUM_RE = re.compile(r"open\.spotify\.com/album/([a-zA-Z0-9]+)")

# Strips YouTube-title noise that hurts a SoundCloud search match: parenthetical/
# bracketed tags like "(Official Audio)", "[Official Music Video]", "(Lyrics)",
# plus trailing "ft./feat./prod." credits. Used only for the SoundCloud fallback
# query - the real YouTube title is still shown to the user and stored on Track.
_TITLE_NOISE_RE = re.compile(
    r"""
    \s*[\(\[]\s*
        (?:official\s*)?
        (?:music\s*)?
        (?:audio|video|lyrics?|visualizer|m/?v|hq|hd|explicit|clean)
        [^\)\]]*
    [\)\]]
    |
    \b(?:ft\.?|feat\.?|prod\.?)\s+.*$
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _soundcloud_query(title: str) -> str:
    cleaned = _TITLE_NOISE_RE.sub("", title).strip(" -–")
    return cleaned or title

import logging
from cogs import style
_log = logging.getLogger("bleedclone")

YDL_OPTS = {
    "format": "bestaudio[acodec=opus]/bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "default_search": "ytsearch1",
    "no_warnings": True,
    # Do not hide extraction errors: the caller needs to know when YouTube
    # has returned LOGIN_REQUIRED / 429 instead of silently returning None.
    "ignoreerrors": False,
    # Kept low on purpose: when YouTube is going to block us, we want to find
    # that out and fall back to SoundCloud in a few seconds, not retry for
    # minutes. With multiple player clients configured (YT_PLAYER_CLIENTS),
    # yt-dlp tries each one, so retries/extractor_retries multiply against
    # every client in the list - a hang here is the queue looking "stuck"
    # to the user with no error message for 1-3 minutes.
    "retries": 1,
    "fragment_retries": 1,
    "extractor_retries": 1,
    "socket_timeout": 8,
}

# Temporary diagnostic switch: set YT_DLP_VERBOSE=true on Railway to get
# yt-dlp's full debug output (including PO Token provider negotiation) in
# the deploy logs for the next play attempt. Turn back off once done —
# this is noisy and not meant to stay on.
if os.getenv("YT_DLP_VERBOSE", "").strip().lower() == "true":
    YDL_OPTS["quiet"] = False
    YDL_OPTS["no_warnings"] = False
    YDL_OPTS["verbose"] = True

# Optional: pick which YouTube clients yt-dlp tries, e.g. YT_PLAYER_CLIENTS=tv,web_safari,mweb
# (default = whatever your yt-dlp version picks). Handy if one client gets blocked.
_clients = [c.strip() for c in os.getenv("YT_PLAYER_CLIENTS", "").split(",") if c.strip()]
if _clients:
    YDL_OPTS["extractor_args"] = {"youtube": {"player_client": _clients}}

# Searching only needs the title + watch URL, so skip format resolution.
# The (more expensive) stream URL is resolved right before playback.
SEARCH_OPTS_EXTRA = {"extract_flat": "in_playlist"}

# Optional authenticated YouTube cookies. Never hard-code cookies in the source.
# On Railway, set YOUTUBE_COOKIES_B64 to a base64-encoded Netscape cookies.txt file.
#
# Separate on/off switch from the cookie value itself, same pattern as the
# GEMINI_SCAN_ENABLED / OPENAI_FALLBACK_ENABLED toggles: a rotated/expired
# cookie is worse than no cookie at all (YouTube sees a session that claims
# to be logged in, fails that check, and returns LOGIN_REQUIRED for every
# client — harder failure than the anonymous + PO-token path). Set
# YOUTUBE_COOKIES_ENABLED=false to stop sending the stored cookie without
# clearing YOUTUBE_COOKIES_B64 itself; unset/anything else = on.
YOUTUBE_COOKIES_ENABLED = os.getenv("YOUTUBE_COOKIES_ENABLED", "true").strip().lower() != "false"
_COOKIE_B64 = os.getenv("YOUTUBE_COOKIES_B64", "").strip() if YOUTUBE_COOKIES_ENABLED else ""
if _COOKIE_B64:
    try:
        _cookie_path = "/tmp/youtube_cookies.txt"
        with open(_cookie_path, "wb") as _f:
            _f.write(base64.b64decode(_COOKIE_B64, validate=True))
        YDL_OPTS["cookiefile"] = _cookie_path
        _txt = open(_cookie_path, "r", errors="replace").read()
        _names = {ln.split("\t")[5] for ln in _txt.splitlines() if ln.count("\t") >= 6 and not ln.startswith("#")}
        _log.warning(f"[music] YouTube cookies loaded: {len(_names)} cookies; "
              f"login cookies present: {bool(_names & {'SID', '__Secure-3PSID', 'LOGIN_INFO'})}")
    except Exception as _exc:
        # Keep anonymous extraction available if the optional cookie secret is invalid.
        _log.warning(f"[music] YOUTUBE_COOKIES_B64 is set but could not be used: {_exc}")
elif not YOUTUBE_COOKIES_ENABLED:
    _log.warning("[music] YOUTUBE_COOKIES_ENABLED=false; ignoring stored cookie, using anonymous YouTube access.")
else:
    _log.warning("[music] No YOUTUBE_COOKIES_B64 set; using anonymous YouTube access.")

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
}

# name -> (ffmpeg audio filter, short description)
EQ_PRESETS = {
    "Flat": ("", "No equalizer effects — the original mix."),
    "Bass Boost": ("bass=g=12", "Boosted low end for a heavier bass sound."),
    "Bass Reducer": ("bass=g=-8", "Reduced low end for a lighter, thinner sound."),
    "Treble Boost": ("treble=g=10", "Boosted high end for crisper highs."),
    "Vocal Boost": ("equalizer=f=3000:width_type=h:width=1000:g=6", "Emphasizes the vocal range."),
}


def _patch_dave_can_encrypt():
    """discord.py decides whether to encrypt voice frames from `dave_session.ready`.
    Some davey builds report ready=False even after the DAVE group was joined, which makes
    the bot send plaintext audio that every client silently drops. Prefer the session's own
    `can_encrypt` flag ("has a key to encrypt with"), falling back to `ready`."""
    try:
        from discord.voice_state import VoiceConnectionState

        def can_encrypt(self) -> bool:
            sess = self.dave_session
            if self.dave_protocol_version == 0 or sess is None:
                return False
            flag = getattr(sess, "can_encrypt", None)
            return bool(flag) if isinstance(flag, bool) else bool(sess.ready)

        VoiceConnectionState.can_encrypt = property(can_encrypt)
    except Exception as exc:  # pragma: no cover
        logging.getLogger("bleedclone").warning(f"[music] could not patch DAVE check: {exc}")


_patch_dave_can_encrypt()


class YouTubeBlocked(RuntimeError):
    """YouTube refused us (login wall / bot check / rate limit / no formats).
    Not fatal: the player falls back to SoundCloud, which needs no cookies."""


class Track:
    def __init__(self, title: str, url: str, stream_url: str, requester: discord.Member):
        self.title = title
        self.url = url
        self.stream_url = stream_url
        self.requester = requester
        self.note: str | None = None  # one-off message to show when this track starts
        self.http_headers: dict = {}  # headers yt-dlp says the stream needs
        self.force_soundcloud = False  # YouTube stream was refused (403): use SoundCloud
        # The resolved stream's audio codec (e.g. "opus", "mp4a.40.2"), set by
        # _refresh_stream_url. Lets _start_playing remux an already-opus
        # stream straight through to Discord (zero re-encoding) instead of
        # always decoding to PCM and re-encoding — see _start_playing.
        self.acodec: str | None = None
        # The resolved stream's protocol (e.g. "https", "m3u8_native"). An
        # HLS-packaged Opus stream (SoundCloud serves these) can't be
        # "-c:a copy" remuxed straight into an Ogg/Opus container the way a
        # YouTube progressive WebM/Opus stream can - ffmpeg fails immediately
        # with "Unsupported codec id in stream 0". Only allow the zero-cost
        # copy path for a non-HLS source - see _start_playing.
        self.protocol: str | None = None


class GuildMusicState:
    def __init__(self):
        self.queue: list[Track] = []
        self.loop_mode = "off"  # off, queue, current
        self.current: Track | None = None
        self.voice_client: discord.VoiceClient | None = None
        self.volume = 1.0  # 1.0 = 100%
        self.audio_source: discord.FFmpegOpusAudio | None = None
        self.eq_filter = ""  # current ffmpeg audio filter, "" = flat
        self.eq_name = "Flat"
        # Bumped whenever we stop playback on purpose (EQ restart, disconnect) so the
        # old source's "after" callback knows not to advance the queue.
        self.generation = 0
        self.position = 0.0  # seconds into the current track, as of segment_start_time
        self.segment_start_time = 0.0  # time.time() when the current ffmpeg segment started
        self.text_channel: discord.abc.Messageable | None = None  # where to report playback errors
        self.lock = asyncio.Lock()  # serializes _play_next / restarts


class EqualizerSelect(discord.ui.Select):
    def __init__(self, cog: "Music", guild_id: int):
        options = [
            discord.SelectOption(label=name, description=desc[:100])
            for name, (_, desc) in EQ_PRESETS.items()
        ]
        super().__init__(placeholder="Choose an EQ preset...", options=options)
        self.cog = cog
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        preset_name = self.values[0]
        filt, desc = EQ_PRESETS[preset_name]
        state = self.cog.get_state(self.guild_id)
        state.eq_filter = filt
        state.eq_name = preset_name

        embed = discord.Embed(
            title="🎚️ Equalizer",
            description=f"Preset set to **{preset_name}** — {desc}\nRestarting the current track with the new EQ...",
            color=discord.Color.blurple(),
        )
        await interaction.response.edit_message(embed=embed, view=self.view)
        await self.cog._restart_current_track(interaction.guild)


class EqualizerView(discord.ui.View):
    def __init__(self, cog: "Music", guild_id: int, author_id: int):
        super().__init__(timeout=120)
        self.author_id = author_id
        self.add_item(EqualizerSelect(cog, guild_id))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the person who ran this command can use this menu.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


class Music(commands.Cog):
    """Play music in a voice channel via YouTube search or a Spotify link
    (Spotify links are resolved to track info only — actual audio always
    streams from YouTube, since Spotify audio itself can't be extracted)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.states: dict[int, GuildMusicState] = {}
        self.session: aiohttp.ClientSession | None = None
        self._spotify_token = None
        self._spotify_token_expires = 0

        # YouTube extraction is deliberately throttled. A single shared lock
        # prevents multiple guilds from hammering YouTube at the same time.
        self._youtube_lock = asyncio.Lock()
        self._youtube_last_request = 0.0
        self._youtube_min_interval = 2.0
        self._youtube_cache: OrderedDict[str, tuple[float, Track]] = OrderedDict()
        self._youtube_cache_ttl = 300.0
        self._youtube_cache_max = 100
        self._youtube_backoff_until = 0.0

    async def cog_load(self):
        try:
            import importlib.metadata as _md
            def _v(n):
                try:
                    return _md.version(n)
                except Exception:
                    return "NOT INSTALLED"
            _log.warning(f"[music] versions: discord.py={discord.__version__} davey={_v('davey')} "
                         f"PyNaCl={_v('PyNaCl')} yt-dlp={_v('yt-dlp')}")
        except Exception:
            pass
        self.session = aiohttp.ClientSession()

    async def cog_unload(self):
        if self.session:
            await self.session.close()

    def get_state(self, guild_id: int) -> GuildMusicState:
        if guild_id not in self.states:
            self.states[guild_id] = GuildMusicState()
        return self.states[guild_id]

    # ---------- spotify ----------

    async def _get_spotify_token(self):
        if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
            return None
        if self._spotify_token and time.time() < self._spotify_token_expires:
            return self._spotify_token
        auth = aiohttp.BasicAuth(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET)
        try:
            async with self.session.post(
                "https://accounts.spotify.com/api/token",
                data={"grant_type": "client_credentials"},
                auth=auth,
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except Exception:
            return None
        self._spotify_token = data["access_token"]
        self._spotify_token_expires = time.time() + data.get("expires_in", 3600) - 60
        return self._spotify_token

    async def _resolve_spotify_oembed(self, url: str):
        """Keyless lookup that works for a single track link — no API credentials needed."""
        try:
            async with self.session.get(
                "https://open.spotify.com/oembed", params={"url": url}
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except Exception:
            return None
        return data.get("title")

    async def _resolve_spotify(self, url: str) -> list[str]:
        """Returns 'title artist' search strings for a Spotify track/playlist/album link."""
        track_match = SPOTIFY_TRACK_RE.search(url)

        # Single tracks: try the free, keyless oEmbed lookup first.
        if track_match:
            title = await self._resolve_spotify_oembed(url)
            if title:
                return [title]

        token = await self._get_spotify_token()
        if token is None:
            return []
        headers = {"Authorization": f"Bearer {token}"}

        if track_match:
            try:
                async with self.session.get(
                    f"https://api.spotify.com/v1/tracks/{track_match.group(1)}", headers=headers
                ) as resp:
                    if resp.status != 200:
                        return []
                    data = await resp.json()
            except Exception:
                return []
            artists = ", ".join(a["name"] for a in data.get("artists", []))
            return [f"{data['name']} {artists}"]

        playlist_match = SPOTIFY_PLAYLIST_RE.search(url)
        album_match = SPOTIFY_ALBUM_RE.search(url)
        if playlist_match or album_match:
            kind = "playlists" if playlist_match else "albums"
            item_id = (playlist_match or album_match).group(1)
            try:
                async with self.session.get(
                    f"https://api.spotify.com/v1/{kind}/{item_id}/tracks?limit=25", headers=headers
                ) as resp:
                    if resp.status != 200:
                        return []
                    data = await resp.json()
            except Exception:
                return []
            queries = []
            for item in data.get("items", []):
                track = item.get("track", item)
                if not track:
                    continue
                artists = ", ".join(a["name"] for a in track.get("artists", []))
                queries.append(f"{track['name']} {artists}")
            return queries

        return []

    # ---------- youtube ----------

    def _friendly_error(self, exc: Exception) -> RuntimeError:
        """Turn a yt-dlp failure into a message that's useful in chat, and
        start a global back-off when YouTube is rate limiting us."""
        text = str(exc).lower()
        if "429" in text or "too many requests" in text or "rate limit" in text:
            self._youtube_backoff_until = time.monotonic() + 60
            return YouTubeBlocked(
                "YouTube is rate-limiting the bot right now. Please wait about a minute before trying again."
            )
        if "sign in to confirm" in text or "login_required" in text or "not a bot" in text:
            return YouTubeBlocked(
                "YouTube is blocking this host and asking for a login (common on cloud hosting)."
            )
        if "video unavailable" in text or "private video" in text or "has been removed" in text:
            return RuntimeError("That video is unavailable.")
        if "age" in text and "restricted" in text:
            return RuntimeError("That video is age-restricted and can't be played without cookies.")
        if "requested format is not available" in text or "no video formats" in text:
            return YouTubeBlocked(
                "No playable audio format was found. yt-dlp may be out of date or missing a JS runtime (Deno)."
            )
        return RuntimeError(f"YouTube extraction failed: {str(exc)[:250]}")

    async def _extract(self, target: str, extra_opts: dict | None = None):
        """Single throttled entry point for every yt-dlp call (search *and* stream
        URL resolution), so all guilds share one rate limit and one back-off."""
        is_youtube = not (target.startswith("scsearch") or "soundcloud.com" in target)
        async with self._youtube_lock:
            now = time.monotonic()
            if is_youtube and now < self._youtube_backoff_until:
                wait = self._youtube_backoff_until - now
                raise YouTubeBlocked(
                    f"YouTube is temporarily rate-limiting the bot. Try again in about {max(1, int(wait))} seconds."
                )

            delay = self._youtube_min_interval - (now - self._youtube_last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            self._youtube_last_request = time.monotonic()

            opts = {**YDL_OPTS, **(extra_opts or {})}

            def run():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(target, download=False)

            loop = asyncio.get_running_loop()
            try:
                return await asyncio.wait_for(loop.run_in_executor(None, run), timeout=25)
            except asyncio.TimeoutError as exc:
                # YouTubeBlocked (not a plain RuntimeError) so _refresh_stream_url's
                # fallback still kicks in and tries SoundCloud instead of just
                # reporting failure - a slow/stalled YouTube response shouldn't
                # leave the queue stuck with no audio when SoundCloud could serve
                # the same song.
                if is_youtube:
                    raise YouTubeBlocked("YouTube took too long to respond.") from exc
                raise RuntimeError("SoundCloud took too long to respond. Try again.") from exc
            except Exception as exc:
                if not is_youtube:
                    raise RuntimeError(f"SoundCloud lookup failed: {str(exc)[:200]}") from exc
                raise self._friendly_error(exc) from exc

    async def _search_soundcloud(self, query: str):
        info = await self._extract(f"scsearch1:{query}", SEARCH_OPTS_EXTRA)
        if info and "entries" in info:
            info = next((entry for entry in (info["entries"] or []) if entry), None)
        return info

    async def _search_youtube(self, query: str):
        """Resolve a query/URL to a Track (title + watch URL; no stream URL yet)."""
        query = query.strip()
        key = query.lower()
        cached = self._youtube_cache.get(key)
        if cached:
            cached_at, track = cached
            if time.monotonic() - cached_at < self._youtube_cache_ttl:
                self._youtube_cache.move_to_end(key)
                return Track(track.title, track.url, "", None)
            self._youtube_cache.pop(key, None)

        is_url = bool(re.match(r"https?://", query, re.I))
        target = query if is_url else f"ytsearch1:{query}"
        from_soundcloud = False
        try:
            info = await self._extract(target, SEARCH_OPTS_EXTRA)
        except YouTubeBlocked as exc:
            if is_url:
                raise
            # No cookies needed: look the song up on SoundCloud instead.
            try:
                info = await self._search_soundcloud(query)
            except RuntimeError:
                raise exc
            from_soundcloud = True

        if info is None:
            return None
        if "entries" in info:
            info = next((entry for entry in (info["entries"] or []) if entry), None)
        if not info:
            return None

        url = info.get("webpage_url") or info.get("url") or ""
        if not url.startswith("http"):
            vid = info.get("id")
            if not vid or from_soundcloud:
                return None
            url = f"https://www.youtube.com/watch?v={vid}"

        track = Track(title=info.get("title") or query, url=url, stream_url="", requester=None)
        self._youtube_cache[key] = (time.monotonic(), track)
        self._youtube_cache.move_to_end(key)
        while len(self._youtube_cache) > self._youtube_cache_max:
            self._youtube_cache.popitem(last=False)
        return Track(track.title, track.url, "", None)

    async def _refresh_stream_url(self, track: "Track") -> str:
        """Stream URLs expire, so resolve a fresh one right before playback."""
        try:
            if track.force_soundcloud and "soundcloud.com" not in (track.url or ""):
                raise YouTubeBlocked("stream refused")
            info = await self._extract(track.url or f"ytsearch1:{track.title}")
        except YouTubeBlocked:
            if "soundcloud.com" in (track.url or ""):
                raise
            # YouTube is blocking this host (no cookies set): play the same song
            # from SoundCloud, which doesn't require a login.
            # Look at several results: the top SoundCloud hit is often a DRM-protected
            # (Go+) preview that can't be streamed, so skip those and take the first playable one.
            info = await self._extract(f"scsearch6:{_soundcloud_query(track.title)}", {"ignoreerrors": True})
            if info and "entries" in info:
                info = next(
                    (entry for entry in (info["entries"] or []) if entry and entry.get("url")),
                    None,
                )
            if not info or not info.get("url"):
                raise RuntimeError("YouTube is blocking this host and I couldn't find the song on SoundCloud either.")
            track.url = info.get("webpage_url") or track.url
            track.note = f"ℹ️ YouTube is blocking this host, so **{track.title}** is playing from SoundCloud."
            track.http_headers = info.get("http_headers") or {}
            track.acodec = info.get("acodec")
            track.protocol = info.get("protocol")
            return info["url"]
        if info and "entries" in info:
            info = next((entry for entry in (info["entries"] or []) if entry), None)
        if not info or not info.get("url"):
            raise RuntimeError("YouTube did not return a playable audio stream.")
        track.http_headers = info.get("http_headers") or {}
        track.acodec = info.get("acodec")
        track.protocol = info.get("protocol")
        return info["url"]

    # ---------- playback ----------

    async def _notify(self, state: GuildMusicState, message: str):
        if state.text_channel is None:
            return
        try:
            await state.text_channel.send(message)
        except discord.HTTPException:
            pass

    async def _play_next(self, guild: discord.Guild):
        state = self.get_state(guild.id)
        async with state.lock:
            while True:
                if state.loop_mode == "current" and state.current:
                    next_track = state.current
                elif state.queue:
                    next_track = state.queue.pop(0)
                    if state.loop_mode == "queue" and state.current:
                        state.queue.append(state.current)
                else:
                    state.current = None
                    return

                state.current = next_track
                try:
                    await self._start_playing(guild, next_track, seek=0.0)
                    return
                except Exception as exc:
                    # Don't leave the queue stuck on a track that can't be played:
                    # report it, drop it, and move on to the next one.
                    await self._notify(state, f"⚠️ Couldn't play **{next_track.title}** — {exc}")
                    if state.loop_mode == "current":
                        state.loop_mode = "off"
                    state.current = None
                    if state.voice_client is None or not state.voice_client.is_connected():
                        return

    async def _start_playing(self, guild: discord.Guild, track: "Track", seek: float = 0.0):
        state = self.get_state(guild.id)
        vc = state.voice_client
        if vc is None or not vc.is_connected():
            raise RuntimeError("I'm not connected to a voice channel.")

        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg isn't installed on the host, so I can't play audio.")

        stream_url = await self._refresh_stream_url(track)
        if track.note:
            await self._notify(state, track.note)
            track.note = None

        before_options = FFMPEG_OPTIONS["before_options"]
        if seek > 0:
            before_options = f"-ss {seek:.2f} " + before_options

        if track.http_headers:
            hdrs = "".join(f"{k}: {v}\r\n" for k, v in track.http_headers.items() if "\n" not in str(v))
            before_options = f'-headers "{hdrs}" ' + before_options

        try:
            kbps = max(64, min(int((vc.channel.bitrate or 96000) // 1000), 510))
        except Exception:
            kbps = 96

        # Volume and EQ both need ffmpeg to actually decode and re-encode the
        # audio. When neither is active AND the source is already Opus (true
        # for YouTube's normal bestaudio stream), skip re-encoding entirely:
        # remux the original Opus packets straight into the Ogg container
        # Discord wants ("-c:a copy"), so the audio Discord receives is a
        # bit-for-bit match of what YouTube/SoundCloud served — no decode,
        # no lossy re-encode, no quality lost to a second generation of
        # compression. This is the main lever for audio quality here; the
        # previous pipeline always decoded to PCM and had Discord's own
        # encoder re-compress it, even at 100% volume with no EQ.
        filters = []
        if abs(state.volume - 1.0) > 1e-6:
            filters.append(f"volume={state.volume:.3f}")
        if state.eq_filter:
            filters.append(state.eq_filter)
        is_hls = (track.protocol or "").lower().startswith("m3u8")
        can_copy = not filters and not is_hls and (track.acodec or "").lower().startswith("opus")

        options = "-vn"
        if filters:
            options += f' -af "{",".join(filters)}"'

        source = discord.FFmpegOpusAudio(
            stream_url,
            bitrate=kbps,
            # Must be None to re-encode: discord.py turns "libopus" (and "opus")
            # into "-c:a copy".
            codec="copy" if can_copy else None,
            before_options=before_options,
            options=options,
        )
        state.audio_source = source
        state.position = seek
        state.segment_start_time = time.time()
        state.generation += 1
        generation = state.generation

        def after_playing(error):
            if error:
                _log.warning(f"[music] playback error in guild {guild.id}: {error}")
            if generation != state.generation:
                # We stopped this source on purpose (EQ change / disconnect) —
                # don't advance the queue.
                return
            if time.time() - state.segment_start_time < 20 and seek == 0 and not track.force_soundcloud:
                # Died right after starting (e.g. YouTube answered the stream with 403):
                # retry the same song once from SoundCloud instead of going silent.
                track.force_soundcloud = True
                state.queue.insert(0, track)
                state.current = None
                _log.warning(f"[music] stream died instantly for {track.title!r}; retrying via SoundCloud")
            fut = asyncio.run_coroutine_threadsafe(self._play_next(guild), self.bot.loop)
            fut.add_done_callback(
                lambda f: f.exception() and _log.warning(f"[music] failed to advance queue: {f.exception()}")
            )

        if vc.is_playing() or vc.is_paused():
            state.generation += 1  # the source being replaced must not advance the queue
            generation = state.generation
            vc.stop()
        # source is always an already-Opus FFmpegOpusAudio now (copy or
        # libopus re-encode — see above), so discord.py skips its own
        # encoder entirely; the encoder-tuning kwargs play() accepts are
        # only used for a raw-PCM source and would be silently ignored here.
        vc.play(source, after=after_playing)
        if seek <= 0:
            await self._notify(state, f"▶️ Now playing **{track.title}**")


    async def _restart_current_track(self, guild: discord.Guild):
        """Restart the current track from where it is now (used for EQ changes)."""
        state = self.get_state(guild.id)
        if state.current is None or state.voice_client is None:
            return
        async with state.lock:
            if state.current is None:
                return
            vc = state.voice_client
            elapsed = 0.0 if vc.is_paused() else time.time() - state.segment_start_time
            resume_at = max(0.0, state.position + elapsed)
            try:
                await self._start_playing(guild, state.current, seek=resume_at)
            except Exception as exc:
                await self._notify(state, f"⚠️ Couldn't apply the EQ — {exc}")

    async def _connect(self, ctx: commands.Context) -> discord.VoiceClient:
        """Join (or move to) the invoker's voice channel, reusing any existing connection."""
        channel = ctx.author.voice.channel
        vc = ctx.guild.voice_client
        if vc is not None and not vc.is_connected():
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
            vc = None
        if vc is None:
            vc = await channel.connect(self_deaf=True)
        elif vc.channel != channel:
            await vc.move_to(channel)
        self.get_state(ctx.guild.id).voice_client = vc

        # Discord voice is end-to-end encrypted (DAVE). Audio sent before the encryption
        # session is ready is dropped by every client, so wait for it. If it never becomes
        # ready, reconnect once to renegotiate.
        if not await self._wait_dave_ready(vc):
            _log.warning("[music] DAVE encryption not ready after join; reconnecting once")
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
            vc = await channel.connect(self_deaf=True)
            self.get_state(ctx.guild.id).voice_client = vc
            if not await self._wait_dave_ready(vc, timeout=12.0):
                _log.warning("[music] DAVE encryption still not ready; audio may be silent")
        return vc

    async def _wait_dave_ready(self, vc: discord.VoiceClient, timeout: float = 8.0) -> bool:
        conn = getattr(vc, "_connection", None)
        if conn is None or not hasattr(conn, "can_encrypt"):
            return True  # can't tell; don't block playback
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if conn.can_encrypt:
                return True
            await asyncio.sleep(0.25)
        return bool(conn.can_encrypt)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        """If the bot is disconnected from voice (kicked, channel deleted, ...), drop its state."""
        if self.bot.user is None or member.id != self.bot.user.id:
            return
        if before.channel is not None and after.channel is None:
            state = self.states.get(member.guild.id)
            if state:
                state.generation += 1
                state.queue.clear()
                state.current = None
                state.voice_client = None
                state.loop_mode = "off"

    @commands.command(name="voicetest", help="Play a 4-second test tone to check that voice audio works.")
    @commands.guild_only()
    async def voicetest(self, ctx: commands.Context):
        if ctx.author.voice is None or ctx.author.voice.channel is None:
            return await ctx.send("Join a voice channel first.")
        vc = await self._connect(ctx)
        if vc.is_playing():
            vc.stop()
        src = discord.FFmpegPCMAudio(
            "sine=frequency=440:duration=4",
            before_options="-f lavfi",
            options="-vn",
        )
        vc.play(src, after=lambda e: _log.warning(f"[music] voicetest finished: {e}"))
        conn = getattr(vc, "_connection", None)
        info = (
            f"dave_version={getattr(conn, 'dave_protocol_version', '?')}, "
            f"can_encrypt={getattr(conn, 'can_encrypt', '?')}, "
            f"session={getattr(getattr(conn, 'dave_session', None), 'status', None)}, "
            f"ready={getattr(getattr(conn, 'dave_session', None), 'ready', None)}, "
            f"sess_can_encrypt={getattr(getattr(conn, 'dave_session', None), 'can_encrypt', None)}, "
            f"epoch={getattr(getattr(conn, 'dave_session', None), 'epoch', None)}, "
            f"users={len(getattr(getattr(conn, 'dave_session', None), 'get_user_ids', lambda: [])())}, "
            f"mode={getattr(vc, 'mode', '?')}, "
            f"ping={getattr(vc, 'latency', 0) * 1000:.0f}ms"
        )
        _log.warning(f"[music] voicetest: {info}")
        await ctx.send(f"🔊 Playing a 4-second beep. Did you hear it?\n`{info}`")

    @commands.hybrid_command(name="play", aliases=["p"], description="Queue a track.")
    @commands.guild_only()
    @app_commands.describe(query="Song name, YouTube link, or Spotify link")
    async def play(self, ctx: commands.Context, *, query: str):
        if ctx.author.voice is None or ctx.author.voice.channel is None:
            return await ctx.send("You need to be in a voice channel first.")

        # Defer FIRST: connecting to voice and searching can take longer than
        # the 3 seconds Discord gives a slash command to respond.
        if ctx.interaction:
            await ctx.defer()

        state = self.get_state(ctx.guild.id)
        state.text_channel = ctx.channel

        try:
            await self._connect(ctx)
        except (discord.ClientException, asyncio.TimeoutError, discord.Forbidden) as exc:
            return await style.err(ctx, f"Couldn't join your voice channel: {exc or 'timed out'}")

        if "open.spotify.com" in query:
            queries = await self._resolve_spotify(query)
            if not queries:
                return await ctx.send(
                    "Couldn't read that Spotify link — make sure `SPOTIFY_CLIENT_ID`/`SPOTIFY_CLIENT_SECRET` "
                    "are set, or the link might be invalid/private."
                )
        else:
            queries = [query]

        single = len(queries) == 1
        added = []
        try:
            for q in queries:
                track = await self._search_youtube(q)
                if not track:
                    continue
                track.requester = ctx.author
                state.queue.append(track)
                added.append(track)
                if single:
                    await ctx.send(f"🎵 Queued **{track.title}**")
                # Start as soon as the first track is ready instead of waiting for
                # an entire playlist to be searched.
                vc = state.voice_client
                playing = bool(vc and (vc.is_playing() or vc.is_paused()))
                if not playing:
                    # Nothing is actually playing, so any leftover "current" track is
                    # stale (failed/finished) and would keep the queue stuck forever.
                    state.current = None
                    await self._play_next(ctx.guild)
        except RuntimeError as exc:
            if added and not single:
                await ctx.send(f"Queued {len(added)} track(s), but I had to stop: {exc}")
            else:
                await style.err(ctx, f"{exc}")
            return
        except Exception as exc:
            return await style.err(ctx, f"Search failed: {str(exc)[:200]}")

        if not added:
            return await ctx.send("Couldn't find anything to play for that.")
        if not single:
            await ctx.send(f"🎵 Queued **{len(added)}** tracks.")

    @commands.hybrid_command(name="skip", aliases=["next", "sk"], description="Skip to the next track.")
    @commands.guild_only()
    async def skip(self, ctx: commands.Context):
        state = self.get_state(ctx.guild.id)
        vc = state.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            if state.loop_mode == "current":
                state.current = None  # otherwise "loop current" would just replay it
            vc.stop()
            await ctx.send("⏭️ Skipped.")
        else:
            await ctx.send("Nothing is playing.")

    @commands.hybrid_command(name="pause", description="Pause the current track.")
    @commands.guild_only()
    async def pause(self, ctx: commands.Context):
        state = self.get_state(ctx.guild.id)
        if state.voice_client is None or not state.voice_client.is_playing():
            return await ctx.send("Nothing is playing right now.")
        # Bank the elapsed time so far, so a later ,eq change (or anything
        # else relying on playback position) resumes from the right spot.
        state.position += time.time() - state.segment_start_time
        state.voice_client.pause()
        await ctx.send("⏸️ Paused.")

    @commands.hybrid_command(name="resume", description="Resume the paused track.")
    @commands.guild_only()
    async def resume(self, ctx: commands.Context):
        state = self.get_state(ctx.guild.id)
        if state.voice_client is None or not state.voice_client.is_paused():
            return await ctx.send("Nothing is paused right now.")
        state.segment_start_time = time.time()  # restart the clock from the resume point
        state.voice_client.resume()
        await ctx.send("▶️ Resumed.")

    @commands.hybrid_command(name="disconnect", aliases=["stop", "dc"], description="Disconnect and stop playing music.")
    @commands.guild_only()
    async def disconnect(self, ctx: commands.Context):
        state = self.get_state(ctx.guild.id)
        state.generation += 1  # stopping must not trigger "play next"
        state.queue.clear()
        state.current = None
        state.loop_mode = "off"
        vc = state.voice_client or ctx.guild.voice_client
        state.voice_client = None
        if vc:
            await vc.disconnect(force=True)
        await ctx.send("👋 Disconnected.")

    @commands.hybrid_command(name="repeat", aliases=["loop"], description="Change the current loop mode.")
    @app_commands.describe(option="off, queue, or current")
    async def repeat(self, ctx: commands.Context, option: str):
        option = option.lower()
        if option not in ("off", "queue", "current"):
            return await ctx.send("Option must be one of: `off`, `queue`, `current`")
        state = self.get_state(ctx.guild.id)
        state.loop_mode = option
        await ctx.send(f"🔁 Loop mode set to **{option}**.")

    @commands.hybrid_command(name="volume", aliases=["vol"], description="Set playback volume (0-200%).")
    @app_commands.describe(percent="Volume percentage, 0-200 (100 = normal)")
    async def volume(self, ctx: commands.Context, percent: commands.Range[int, 0, 200]):
        state = self.get_state(ctx.guild.id)
        state.volume = percent / 100
        # Volume is now an ffmpeg filter (needed to get the zero-re-encode
        # "copy" path at 100%/flat EQ — see _start_playing), not a live
        # Python-side multiplier, so changing it means restarting the
        # track at the current position, same as an EQ change does.
        if state.voice_client and (state.voice_client.is_playing() or state.voice_client.is_paused()):
            await self._restart_current_track(ctx.guild)
        await ctx.send(f"🔊 Volume set to **{percent}%**.")

    @commands.hybrid_command(name="equalizer", aliases=["eq"], description="Adjust the audio equalizer for the current track.")
    async def equalizer(self, ctx: commands.Context):
        state = self.get_state(ctx.guild.id)
        if state.voice_client is None or not state.voice_client.is_connected() or state.current is None:
            return await ctx.send("Nothing is playing right now.")

        embed = discord.Embed(
            title="🎚️ Equalizer",
            description=(
                f"Current preset: **{state.eq_name}**\n\n"
                "Pick a preset below — playback will resume from this same spot with the new EQ "
                "(a brief sub-second blip while it reconnects, not a restart). Only you can use this menu."
            ),
            color=discord.Color.blurple(),
        )
        view = EqualizerView(self, ctx.guild.id, ctx.author.id)
        await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(name="queue", description="Show the current queue.")
    async def queue_cmd(self, ctx: commands.Context):
        state = self.get_state(ctx.guild.id)
        if not state.current and not state.queue:
            return await ctx.send("Nothing is queued.")
        lines = []
        if state.current:
            lines.append(f"**Now playing:** {state.current.title}")
        for i, t in enumerate(state.queue[:10], start=1):
            lines.append(f"{i}. {t.title}")
        await ctx.send("\n".join(lines))


async def setup(bot: commands.Bot):
    await bot.add_cog(Music(bot))
