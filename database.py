"""
Shared SQLite database layer.

Every cog imports `db` (a Database instance) from here and calls its async
methods. Using one shared aiosqlite connection keeps things simple for a
single-process bot.
"""

import json
import os
import time

import aiosqlite


# On Railway we point this at a mounted Volume (e.g. /app/data/bleedclone.sqlite3)
# so the database survives redeploys. Locally, it just defaults to a file in
# this folder.
DB_PATH = os.getenv("DB_PATH", "bleedclone.sqlite3")


SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_config (
    guild_id INTEGER PRIMARY KEY,
    prefix TEXT DEFAULT ',',
    welcome_channel_id INTEGER,
    welcome_message TEXT,
    goodbye_channel_id INTEGER,
    goodbye_message TEXT,
    mute_role_id INTEGER,
    starboard_channel_id INTEGER,
    starboard_threshold INTEGER DEFAULT 3,
    voicemaster_category_id INTEGER,
    voicemaster_join_channel_id INTEGER,
    jail_role_id INTEGER,
    jail_channel_id INTEGER,
    voicemaster_default_name TEXT DEFAULT '{user}''s Channel',
    voicemaster_default_bitrate INTEGER,
    voicemaster_default_region TEXT,
    voicemaster_join_role_id INTEGER,
    starboard_locked INTEGER DEFAULT 0,
    starboard_emoji TEXT DEFAULT '⭐',
    starboard_selfstar INTEGER DEFAULT 1,
    starboard_color TEXT,
    starboard_timestamp INTEGER DEFAULT 1,
    starboard_jumpurl INTEGER DEFAULT 1,
    starboard_attachments INTEGER DEFAULT 1,
    booster_base_role_id INTEGER,
    booster_award_role_id INTEGER,
    vanity_phrase TEXT,
    vanity_message TEXT,
    vanity_award_channel_id INTEGER,
    content_filter_enabled INTEGER DEFAULT 0,
    content_filter_log_channel_id INTEGER,
    content_filter_action TEXT DEFAULT 'delete',
    image_mute_role_id INTEGER,
    reaction_mute_role_id INTEGER
);

CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS autoresponders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    trigger TEXT,
    response TEXT,
    exact_match INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS reaction_roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    message_id INTEGER,
    channel_id INTEGER,
    emoji TEXT,
    role_id INTEGER
);

CREATE TABLE IF NOT EXISTS button_roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    message_id INTEGER,
    channel_id INTEGER,
    label TEXT,
    role_id INTEGER,
    custom_id TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS starboard_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    original_message_id INTEGER UNIQUE,
    starboard_message_id INTEGER,
    star_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ticket_panels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER,
    message_id INTEGER,
    category_id INTEGER,
    support_role_id INTEGER,
    panel_title TEXT,
    panel_description TEXT,
    button_label TEXT DEFAULT 'Open Ticket',
    custom_id TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER UNIQUE,
    owner_id INTEGER,
    panel_id INTEGER,
    status TEXT DEFAULT 'open',
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS giveaways (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER,
    message_id INTEGER UNIQUE,
    prize TEXT,
    winner_count INTEGER,
    host_id INTEGER,
    end_time INTEGER,
    ended INTEGER DEFAULT 0,
    description TEXT,
    thumbnail_url TEXT,
    image_url TEXT,
    required_roles TEXT
);

CREATE TABLE IF NOT EXISTS giveaway_entries (
    giveaway_id INTEGER,
    user_id INTEGER,
    PRIMARY KEY (giveaway_id, user_id)
);

CREATE TABLE IF NOT EXISTS voicemaster_channels (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER,
    owner_id INTEGER
);

CREATE TABLE IF NOT EXISTS antinuke_config (
    guild_id INTEGER PRIMARY KEY,
    enabled INTEGER DEFAULT 0,
    -- Every module defaults OFF. Nothing here should act until an admin
    -- explicitly turns it on themselves.
    vanity INTEGER DEFAULT 0,
    botadd INTEGER DEFAULT 0,
    ban INTEGER DEFAULT 0,
    kick INTEGER DEFAULT 0,
    role INTEGER DEFAULT 0,
    log_channel_id INTEGER
);

CREATE TABLE IF NOT EXISTS antinuke_whitelist (
    guild_id INTEGER,
    user_id INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS antiraid_config (
    guild_id INTEGER PRIMARY KEY,
    enabled INTEGER DEFAULT 0,
    massjoin_count INTEGER DEFAULT 10,
    massjoin_seconds INTEGER DEFAULT 10,
    min_account_age_days INTEGER DEFAULT 0,
    raid_mode INTEGER DEFAULT 0,
    log_channel_id INTEGER
);

CREATE TABLE IF NOT EXISTS guard_admins (
    guild_id INTEGER,
    user_id INTEGER,
    scope TEXT,
    PRIMARY KEY (guild_id, user_id, scope)
);

CREATE TABLE IF NOT EXISTS antinuke_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    kind TEXT,
    name TEXT,
    data TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS mod_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    case_no INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    action TEXT,
    reason TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS case_proof (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    case_no INTEGER,
    url TEXT
);

CREATE TABLE IF NOT EXISTS warn_punish (
    guild_id INTEGER,
    count INTEGER,
    action TEXT,
    minutes INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, count)
);

CREATE TABLE IF NOT EXISTS ticket_blacklist (
    guild_id INTEGER,
    user_id INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS ticket_staff (
    guild_id INTEGER,
    role_id INTEGER,
    PRIMARY KEY (guild_id, role_id)
);

CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER,
    kind TEXT,
    url TEXT,
    last_id TEXT,
    UNIQUE (guild_id, channel_id, url)
);

CREATE TABLE IF NOT EXISTS role_backups (
    guild_id INTEGER,
    user_id INTEGER,
    role_ids TEXT,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS antiraid_words (
    guild_id INTEGER NOT NULL,
    word TEXT NOT NULL,
    PRIMARY KEY (guild_id, word)
);

CREATE TABLE IF NOT EXISTS antiraid_whitelist (
    guild_id INTEGER,
    user_id INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS filter_words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    word TEXT
);

CREATE TABLE IF NOT EXISTS filter_config (
    guild_id INTEGER PRIMARY KEY,
    invites INTEGER DEFAULT 0,
    spam INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS guild_filter_words (
    guild_id INTEGER NOT NULL,
    word TEXT NOT NULL,
    PRIMARY KEY (guild_id, word)
);

CREATE TABLE IF NOT EXISTS invite_joins (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    inviter_id INTEGER,
    invite_code TEXT,
    joined_at REAL,
    left_at REAL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS invite_counts (
    guild_id INTEGER NOT NULL,
    inviter_id INTEGER NOT NULL,
    regular INTEGER DEFAULT 0,
    leaves INTEGER DEFAULT 0,
    fake INTEGER DEFAULT 0,
    bonus INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, inviter_id)
);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    channel_id INTEGER,
    guild_id INTEGER,
    remind_at REAL NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    done INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    question TEXT NOT NULL,
    options TEXT NOT NULL,
    creator_id INTEGER,
    ends_at REAL,
    closed INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS suggestion_config (
    guild_id INTEGER PRIMARY KEY,
    channel_id INTEGER,
    next_id INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS suggestions (
    guild_id INTEGER NOT NULL,
    local_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    message_id INTEGER,
    content TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    created_at REAL,
    PRIMARY KEY (guild_id, local_id)
);

CREATE TABLE IF NOT EXISTS birthday_config (
    guild_id INTEGER PRIMARY KEY,
    channel_id INTEGER,
    role_id INTEGER,
    last_announced TEXT
);

CREATE TABLE IF NOT EXISTS birthdays (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    month INTEGER NOT NULL,
    day INTEGER NOT NULL,
    year INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS verify_config (
    guild_id INTEGER PRIMARY KEY,
    channel_id INTEGER,
    message_id INTEGER,
    role_id INTEGER,
    unverified_role_id INTEGER,
    log_channel_id INTEGER,
    min_age_days INTEGER DEFAULT 0,
    title TEXT,
    description TEXT,
    enabled INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS verify_blacklist (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    reason TEXT,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS server_backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    name TEXT,
    created_at REAL NOT NULL,
    auto INTEGER DEFAULT 0,
    data BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS backup_settings (
    guild_id INTEGER PRIMARY KEY,
    auto_hours INTEGER DEFAULT 0,
    last_auto REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pending_role_restores (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role_names TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS notify_config (
    guild_id INTEGER PRIMARY KEY,
    owner_id INTEGER,
    name TEXT
);

CREATE TABLE IF NOT EXISTS notify_optin (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS notify_pending (
    user_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    invite TEXT NOT NULL,
    expires REAL NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);

CREATE TABLE IF NOT EXISTS filter_word_actions (
    guild_id INTEGER NOT NULL,
    word TEXT NOT NULL,
    action TEXT NOT NULL,
    minutes INTEGER,
    PRIMARY KEY (guild_id, word)
);

CREATE TABLE IF NOT EXISTS schema_flags (
    name TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS filter_exempt (
    guild_id INTEGER NOT NULL,
    kind TEXT NOT NULL,          -- 'channel' or 'role'
    target_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, kind, target_id)
);

CREATE TABLE IF NOT EXISTS autoroles (
    guild_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'human',   -- 'human' or 'bot'
    duration INTEGER,                     -- seconds; NULL = permanent
    PRIMARY KEY (guild_id, role_id, kind)
);

CREATE TABLE IF NOT EXISTS temp_roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    remove_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS level_config (
    guild_id INTEGER PRIMARY KEY,
    enabled INTEGER DEFAULT 0,
    xp_min INTEGER DEFAULT 15,
    xp_max INTEGER DEFAULT 25,
    cooldown INTEGER DEFAULT 60,
    voice_enabled INTEGER DEFAULT 1,
    voice_xp INTEGER DEFAULT 10,
    announce_channel_id INTEGER,
    message TEXT DEFAULT '{user} reached **level {level}**!'
);

CREATE TABLE IF NOT EXISTS level_xp (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                   -- 'text' or 'voice'
    xp INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id, kind)
);

CREATE TABLE IF NOT EXISTS level_roles (
    guild_id INTEGER NOT NULL,
    level INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, level)
);

CREATE TABLE IF NOT EXISTS tags (
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    content TEXT NOT NULL,
    author_id INTEGER,
    PRIMARY KEY (guild_id, name)
);

CREATE TABLE IF NOT EXISTS immune (
    guild_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                   -- 'user' or 'role'
    PRIMARY KEY (guild_id, target_id)
);

CREATE TABLE IF NOT EXISTS autothreads (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS staff_roles (
    guild_id INTEGER,
    role_id INTEGER,
    PRIMARY KEY (guild_id, role_id)
);

CREATE TABLE IF NOT EXISTS temp_bans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    unban_time INTEGER
);

CREATE TABLE IF NOT EXISTS hardbans (
    guild_id INTEGER,
    user_id INTEGER,
    reason TEXT,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS jailed_members (
    guild_id INTEGER,
    user_id INTEGER,
    previous_roles TEXT,
    jail_until INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS command_aliases (
    guild_id INTEGER,
    alias TEXT,
    command TEXT,
    PRIMARY KEY (guild_id, alias)
);

CREATE TABLE IF NOT EXISTS afk_status (
    guild_id INTEGER,
    user_id INTEGER,
    reason TEXT,
    set_at INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS starboard_ignored (
    guild_id INTEGER,
    channel_id INTEGER,
    PRIMARY KEY (guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS booster_roles (
    guild_id INTEGER,
    user_id INTEGER,
    role_id INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS vanity_roles (
    guild_id INTEGER,
    role_id INTEGER,
    PRIMARY KEY (guild_id, role_id)
);

CREATE TABLE IF NOT EXISTS vanity_members (
    guild_id INTEGER,
    user_id INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS log_config (
    guild_id INTEGER,
    category TEXT,
    channel_id INTEGER,
    PRIMARY KEY (guild_id, category)
);

CREATE TABLE IF NOT EXISTS log_ignored (
    guild_id INTEGER,
    channel_id INTEGER,
    PRIMARY KEY (guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS fake_permissions (
    guild_id INTEGER,
    role_id INTEGER,
    permission TEXT,
    PRIMARY KEY (guild_id, role_id, permission)
);

CREATE TABLE IF NOT EXISTS welcome_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER,
    message TEXT
);

CREATE TABLE IF NOT EXISTS goodbye_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER,
    message TEXT
);

CREATE TABLE IF NOT EXISTS boost_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER,
    message TEXT
);

CREATE TABLE IF NOT EXISTS blacklist (
    user_id INTEGER PRIMARY KEY,
    reason TEXT,
    added_at INTEGER
);

CREATE TABLE IF NOT EXISTS permitted_users (
    user_id INTEGER PRIMARY KEY,
    added_at INTEGER
);

CREATE TABLE IF NOT EXISTS bot_coowners (
    user_id INTEGER PRIMARY KEY,
    added_at INTEGER
);

CREATE TABLE IF NOT EXISTS global_filter_words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    word TEXT UNIQUE
);

-- Server/message/voice statistics (,userstats, ,serverstats). One row per
-- user+channel+day so lookback windows (1d/7d/30d) are just a SUM over
-- days >= some cutoff, with no separate rollup job needed.
CREATE TABLE IF NOT EXISTS stat_messages (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id, channel_id, day)
);

CREATE TABLE IF NOT EXISTS stat_voice (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id, channel_id, day)
);

-- Family system (,marry, ,adopt, ,family, ,runaway, ,divorce). Global,
-- not per-guild — a marriage/adoption isn't tied to one server.
CREATE TABLE IF NOT EXISTS marriages (
    user_a INTEGER NOT NULL,
    user_b INTEGER NOT NULL,
    married_at INTEGER NOT NULL,
    PRIMARY KEY (user_a, user_b)
);

CREATE TABLE IF NOT EXISTS adoptions (
    child_id INTEGER PRIMARY KEY,
    parent_id INTEGER NOT NULL,
    adopted_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS mod_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    moderator_id INTEGER,
    action TEXT,
    created_at INTEGER
);

CREATE TABLE IF NOT EXISTS nuke_schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    channel_id INTEGER UNIQUE,
    interval_minutes INTEGER,
    message TEXT,
    next_run INTEGER
);

CREATE TABLE IF NOT EXISTS settings_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(guild_id, name)
);

CREATE TABLE IF NOT EXISTS forced_nicknames (
    guild_id INTEGER,
    user_id INTEGER,
    nickname TEXT,
    PRIMARY KEY (guild_id, user_id)
);
"""


class Database:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def connect(self):
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row

        # No PRAGMAs were ever set, so every command was running on SQLite's
        # default journal mode (full fsync to disk on every single commit —
        # and nearly every command does several sequential writes, each
        # with its own commit). On Railway's mounted Volume that fsync
        # latency adds up fast and is the main reason commands felt slow.
        # WAL mode batches/checkpoints writes instead of fsyncing per-commit,
        # synchronous=NORMAL is the standard safe-with-WAL tradeoff, and
        # busy_timeout makes concurrent access wait briefly and retry
        # instead of immediately erroring with "database is locked".
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA synchronous=NORMAL")
        await self.conn.execute("PRAGMA busy_timeout=5000")

        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

        await self._migrate()

    async def _migrate(self):
        """Add columns to tables that already existed before this field was
        introduced."""

        migrations = [
            ("guild_config", "prefix", "TEXT DEFAULT ','"),
            ("guild_config", "jail_role_id", "INTEGER"),
            ("guild_config", "jail_channel_id", "INTEGER"),

            ("giveaways", "description", "TEXT"),
            ("giveaways", "thumbnail_url", "TEXT"),
            ("giveaways", "image_url", "TEXT"),
            ("giveaways", "required_roles", "TEXT"),

            (
                "guild_config",
                "voicemaster_default_name",
                "TEXT DEFAULT '{user}''s Channel'",
            ),
            ("guild_config", "voicemaster_default_bitrate", "INTEGER"),
            ("guild_config", "voicemaster_default_region", "TEXT"),
            ("guild_config", "voicemaster_join_role_id", "INTEGER"),

            ("guild_config", "starboard_locked", "INTEGER DEFAULT 0"),
            ("guild_config", "starboard_emoji", "TEXT DEFAULT '⭐'"),
            ("guild_config", "starboard_selfstar", "INTEGER DEFAULT 1"),
            ("guild_config", "starboard_color", "TEXT"),
            ("guild_config", "starboard_timestamp", "INTEGER DEFAULT 1"),
            ("guild_config", "starboard_jumpurl", "INTEGER DEFAULT 1"),
            ("guild_config", "starboard_attachments", "INTEGER DEFAULT 1"),

            ("guild_config", "booster_base_role_id", "INTEGER"),
            ("guild_config", "booster_award_role_id", "INTEGER"),

            ("guild_config", "vanity_phrase", "TEXT"),
            ("guild_config", "vanity_message", "TEXT"),
            ("guild_config", "vanity_award_channel_id", "INTEGER"),

            ("guild_config", "content_filter_enabled", "INTEGER DEFAULT 0"),
            ("guild_config", "content_filter_log_channel_id", "INTEGER"),
            ("guild_config", "content_filter_action", "TEXT DEFAULT 'delete'"),

            ("guild_config", "image_mute_role_id", "INTEGER"),
            ("guild_config", "reaction_mute_role_id", "INTEGER"),

            ("jailed_members", "jail_until", "INTEGER"),

            # Spam / word filter customization (defaults keep the old behavior).
            ("filter_config", "flood_messages", "INTEGER DEFAULT 5"),
            ("filter_config", "flood_seconds", "INTEGER DEFAULT 5"),
            ("filter_config", "duplicate_count", "INTEGER DEFAULT 3"),
            ("filter_config", "duplicate_seconds", "INTEGER DEFAULT 20"),
            ("filter_config", "mention_limit", "INTEGER DEFAULT 5"),
            ("filter_config", "caps_percent", "INTEGER DEFAULT 0"),
            ("filter_config", "emoji_limit", "INTEGER DEFAULT 0"),
            ("filter_config", "spam_action", "TEXT DEFAULT 'warn'"),
            ("filter_config", "word_action", "TEXT DEFAULT 'timeout'"),
            ("filter_config", "timeout_minutes", "INTEGER DEFAULT 5"),
            ("verify_config", "captcha", "INTEGER DEFAULT 0"),
            ("filter_config", "gif_scan", "INTEGER DEFAULT 1"),
            ("filter_config", "gif_ocr", "INTEGER DEFAULT 1"),
            ("filter_config", "gif_nsfw", "INTEGER DEFAULT 1"),
            ("filter_config", "nsfw_action", "TEXT DEFAULT 'delete'"),
            ("filter_config", "scan_staff", "INTEGER DEFAULT 0"),
            ("filter_config", "match_mode", "TEXT DEFAULT 'aggressive'"),
            ("filter_config", "use_global_words", "INTEGER DEFAULT 1"),
            ("filter_config", "invite_action", "TEXT DEFAULT 'timeout'"),
            ("filter_config", "mods", "TEXT DEFAULT '{}'"),
            ("filter_config", "log_channel_id", "INTEGER"),
            ("antiraid_config", "massjoin", "INTEGER DEFAULT 1"),
            ("antiraid_config", "username", "INTEGER DEFAULT 0"),
            ("antiraid_config", "username_action", "TEXT DEFAULT 'kick'"),
            ("antiraid_config", "dehoist", "INTEGER DEFAULT 0"),
            ("antiraid_config", "massmention", "INTEGER DEFAULT 0"),
            ("antiraid_config", "massmention_limit", "INTEGER DEFAULT 10"),
            ("antiraid_config", "massmention_action", "TEXT DEFAULT 'ban'"),
            ("antiraid_config", "unverifiedbot", "INTEGER DEFAULT 0"),
            ("antinuke_config", "channel", "INTEGER DEFAULT 1"),
            ("antinuke_config", "opts", "TEXT DEFAULT '{}'"),
            ("antinuke_config", "permguard", "INTEGER DEFAULT 0"),
            ("antiraid_config", "avatar", "INTEGER DEFAULT 0"),
            ("antiraid_config", "avatar_action", "TEXT DEFAULT 'kick'"),
            ("antiraid_config", "lockdown", "INTEGER DEFAULT 0"),
            ("antiraid_config", "newaccounts_action", "TEXT DEFAULT 'kick'"),
            ("tickets", "claimed_by", "INTEGER"),
            ("tickets", "closed_at", "INTEGER"),
            ("tickets", "topic", "TEXT"),
            ("warnings", "proof", "TEXT"),
            ("antiraid_config", "selfbot", "INTEGER DEFAULT 1"),
            ("antiraid_config", "selfbot_action", "TEXT DEFAULT 'ban'"),
            ("antiraid_config", "selfbot_messages", "INTEGER DEFAULT 6"),
            ("antiraid_config", "selfbot_seconds", "INTEGER DEFAULT 8"),
            ("antiraid_config", "selfbot_channels", "INTEGER DEFAULT 3"),

            # Settings dashboard (`,settings`)
            ("guild_config", "embed_color", "TEXT"),
            ("guild_config", "server_timezone", "TEXT DEFAULT 'UTC'"),
            ("guild_config", "reason_enforcement", "INTEGER DEFAULT 0"),
            ("guild_config", "default_timeout_seconds", "INTEGER DEFAULT 600"),
            ("guild_config", "default_mute_seconds", "INTEGER DEFAULT 3600"),
            ("guild_config", "default_jail_seconds", "INTEGER DEFAULT 86400"),
            ("guild_config", "default_ban_purge_days", "INTEGER DEFAULT 0"),
            ("guild_config", "jail_message", "TEXT"),
            ("guild_config", "mod_log_channel_id", "INTEGER"),
        ]

        for table, column, coltype in migrations:
            try:
                await self.conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {coltype}"
                )
                await self.conn.commit()
            except aiosqlite.OperationalError:
                # Column already exists.
                pass

        # One-time: filtered words used to be shared across every server through the
        # bot-wide list. Turn that off everywhere; servers keep only their own words.
        cur = await self.conn.execute("SELECT 1 FROM schema_flags WHERE name = 'filter_global_off'")
        if await cur.fetchone() is None:
            await self.conn.execute("UPDATE filter_config SET use_global_words = 0")
            await self.conn.execute("INSERT INTO schema_flags (name) VALUES ('filter_global_off')")
            await self.conn.commit()

        # Copy old per-server filter words into the global filter table.
        await self.conn.execute(
            "INSERT OR IGNORE INTO global_filter_words (word) "
            "SELECT word FROM filter_words "
            "WHERE word IS NOT NULL AND TRIM(word) != ''"
        )
        await self.conn.commit()

        # One-time: antinuke/antiraid used to ship with most protection
        # modules defaulting to "enabled" (gated only by one master toggle
        # with no confirmation), so turning the master switch on armed a
        # pile of pre-picked punishments nobody had actually chosen. Force
        # every guild back to a clean, fully-disabled slate across both
        # systems — nothing acts again until it's explicitly turned on.
        cur = await self.conn.execute("SELECT 1 FROM schema_flags WHERE name = 'antinuke_antiraid_full_reset'")
        if await cur.fetchone() is None:
            await self.conn.execute(
                "UPDATE antinuke_config SET enabled = 0, vanity = 0, botadd = 0, "
                "ban = 0, kick = 0, role = 0, channel = 0, permguard = 0"
            )
            await self.conn.execute(
                "UPDATE antiraid_config SET enabled = 0, massjoin = 0, username = 0, "
                "dehoist = 0, massmention = 0, unverifiedbot = 0, avatar = 0, "
                "selfbot = 0, raid_mode = 0"
            )
            cur2 = await self.conn.execute(
                "SELECT guild_id, opts FROM antinuke_config "
                "WHERE opts IS NOT NULL AND opts != '{}'"
            )
            for row in await cur2.fetchall():
                try:
                    data = json.loads(row["opts"] or "{}")
                except (ValueError, TypeError):
                    continue
                modules = data.get("modules")
                if isinstance(modules, dict):
                    changed = False
                    for mod in modules.values():
                        if isinstance(mod, dict) and mod.get("enabled"):
                            mod["enabled"] = 0
                            changed = True
                    if changed:
                        await self.conn.execute(
                            "UPDATE antinuke_config SET opts = ? WHERE guild_id = ?",
                            (json.dumps(data), row["guild_id"]),
                        )
            await self.conn.execute("INSERT INTO schema_flags (name) VALUES ('antinuke_antiraid_full_reset')")
            await self.conn.commit()

    # ============================================================
    # GUILD CONFIG
    # ============================================================

    async def get_guild_config(self, guild_id: int) -> aiosqlite.Row:
        cur = await self.conn.execute(
            "SELECT * FROM guild_config WHERE guild_id = ?",
            (guild_id,),
        )
        row = await cur.fetchone()

        if row is None:
            await self.conn.execute(
                "INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)",
                (guild_id,),
            )
            await self.conn.commit()

            cur = await self.conn.execute(
                "SELECT * FROM guild_config WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cur.fetchone()

        return row

    async def set_guild_config(self, guild_id: int, **fields):
        if not fields:
            return

        await self.get_guild_config(guild_id)

        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [guild_id]

        await self.conn.execute(
            f"UPDATE guild_config SET {cols} WHERE guild_id = ?",
            values,
        )
        await self.conn.commit()

    # ============================================================
    # WARNINGS
    # ============================================================

    async def add_warning(self, guild_id, user_id, moderator_id, reason):
        await self.conn.execute(
            "INSERT INTO warnings "
            "(guild_id, user_id, moderator_id, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                guild_id,
                user_id,
                moderator_id,
                reason,
                int(time.time()),
            ),
        )
        await self.conn.commit()

    async def get_warnings(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM warnings "
            "WHERE guild_id = ? AND user_id = ? "
            "ORDER BY created_at DESC",
            (guild_id, user_id),
        )
        return await cur.fetchall()

    async def clear_warnings(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM warnings WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    # ============================================================
    # AUTORESPONDERS
    # ============================================================

    async def add_autoresponder(
        self,
        guild_id,
        trigger,
        response,
        exact_match=False,
    ):
        await self.conn.execute(
            "INSERT INTO autoresponders "
            "(guild_id, trigger, response, exact_match) "
            "VALUES (?, ?, ?, ?)",
            (
                guild_id,
                trigger.lower(),
                response,
                int(exact_match),
            ),
        )
        await self.conn.commit()

    async def remove_autoresponder(self, guild_id, trigger):
        await self.conn.execute(
            "DELETE FROM autoresponders "
            "WHERE guild_id = ? AND trigger = ?",
            (guild_id, trigger.lower()),
        )
        await self.conn.commit()

    async def get_autoresponders(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM autoresponders WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    # ============================================================
    # REACTION ROLES
    # ============================================================

    async def add_reaction_role(
        self,
        guild_id,
        message_id,
        channel_id,
        emoji,
        role_id,
    ):
        await self.conn.execute(
            "INSERT INTO reaction_roles "
            "(guild_id, message_id, channel_id, emoji, role_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                guild_id,
                message_id,
                channel_id,
                emoji,
                role_id,
            ),
        )
        await self.conn.commit()

    async def remove_reaction_role(self, message_id, emoji):
        await self.conn.execute(
            "DELETE FROM reaction_roles "
            "WHERE message_id = ? AND emoji = ?",
            (message_id, emoji),
        )
        await self.conn.commit()

    async def get_reaction_role(self, message_id, emoji):
        cur = await self.conn.execute(
            "SELECT * FROM reaction_roles "
            "WHERE message_id = ? AND emoji = ?",
            (message_id, emoji),
        )
        return await cur.fetchone()

    async def get_reaction_roles_for_guild(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM reaction_roles WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    async def remove_reaction_roles_for_message(self, message_id):
        await self.conn.execute(
            "DELETE FROM reaction_roles WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()

    async def reset_reaction_roles(self, guild_id):
        await self.conn.execute(
            "DELETE FROM reaction_roles WHERE guild_id = ?",
            (guild_id,),
        )
        await self.conn.commit()

    # ============================================================
    # BUTTON ROLES
    # ============================================================

    async def add_button_role(
        self,
        guild_id,
        message_id,
        channel_id,
        label,
        role_id,
        custom_id,
    ):
        await self.conn.execute(
            "INSERT INTO button_roles "
            "(guild_id, message_id, channel_id, label, role_id, custom_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                guild_id,
                message_id,
                channel_id,
                label,
                role_id,
                custom_id,
            ),
        )
        await self.conn.commit()

    async def get_button_role(self, custom_id):
        cur = await self.conn.execute(
            "SELECT * FROM button_roles WHERE custom_id = ?",
            (custom_id,),
        )
        return await cur.fetchone()

    async def get_all_button_roles(self):
        cur = await self.conn.execute(
            "SELECT * FROM button_roles"
        )
        return await cur.fetchall()

    async def get_button_roles_for_guild(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM button_roles WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    async def remove_button_role(self, custom_id):
        await self.conn.execute(
            "DELETE FROM button_roles WHERE custom_id = ?",
            (custom_id,),
        )
        await self.conn.commit()

    async def remove_button_roles_for_message(self, message_id):
        await self.conn.execute(
            "DELETE FROM button_roles WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()

    async def reset_button_roles(self, guild_id):
        await self.conn.execute(
            "DELETE FROM button_roles WHERE guild_id = ?",
            (guild_id,),
        )
        await self.conn.commit()

    # ============================================================
    # STARBOARD
    # ============================================================

    async def get_starboard_post(self, original_message_id):
        cur = await self.conn.execute(
            "SELECT * FROM starboard_posts "
            "WHERE original_message_id = ?",
            (original_message_id,),
        )
        return await cur.fetchone()

    async def upsert_starboard_post(
        self,
        guild_id,
        original_message_id,
        starboard_message_id,
        star_count,
    ):
        existing = await self.get_starboard_post(
            original_message_id
        )

        if existing:
            await self.conn.execute(
                "UPDATE starboard_posts "
                "SET star_count = ?, starboard_message_id = ? "
                "WHERE original_message_id = ?",
                (
                    star_count,
                    starboard_message_id,
                    original_message_id,
                ),
            )
        else:
            await self.conn.execute(
                "INSERT INTO starboard_posts "
                "(guild_id, original_message_id, "
                "starboard_message_id, star_count) "
                "VALUES (?, ?, ?, ?)",
                (
                    guild_id,
                    original_message_id,
                    starboard_message_id,
                    star_count,
                ),
            )

        await self.conn.commit()

    # ============================================================
    # TICKETS
    # ============================================================

    async def add_ticket_panel(
        self,
        guild_id,
        channel_id,
        message_id,
        category_id,
        support_role_id,
        title,
        description,
        button_label,
        custom_id,
    ):
        await self.conn.execute(
            "INSERT INTO ticket_panels "
            "(guild_id, channel_id, message_id, category_id, "
            "support_role_id, panel_title, panel_description, "
            "button_label, custom_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                guild_id,
                channel_id,
                message_id,
                category_id,
                support_role_id,
                title,
                description,
                button_label,
                custom_id,
            ),
        )
        await self.conn.commit()

    async def get_ticket_panel(self, custom_id):
        cur = await self.conn.execute(
            "SELECT * FROM ticket_panels WHERE custom_id = ?",
            (custom_id,),
        )
        return await cur.fetchone()

    async def create_ticket(
        self,
        guild_id,
        channel_id,
        owner_id,
        panel_id,
    ):
        await self.conn.execute(
            "INSERT INTO tickets "
            "(guild_id, channel_id, owner_id, panel_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                guild_id,
                channel_id,
                owner_id,
                panel_id,
                int(time.time()),
            ),
        )
        await self.conn.commit()

    async def get_ticket(self, channel_id):
        cur = await self.conn.execute(
            "SELECT * FROM tickets WHERE channel_id = ?",
            (channel_id,),
        )
        return await cur.fetchone()

    async def close_ticket(self, channel_id):
        await self.conn.execute(
            "UPDATE tickets SET status = 'closed' "
            "WHERE channel_id = ?",
            (channel_id,),
        )
        await self.conn.commit()

    async def get_open_ticket_for_user(
        self,
        guild_id,
        owner_id,
        panel_id,
    ):
        cur = await self.conn.execute(
            "SELECT * FROM tickets "
            "WHERE guild_id = ? "
            "AND owner_id = ? "
            "AND panel_id = ? "
            "AND status = 'open'",
            (
                guild_id,
                owner_id,
                panel_id,
            ),
        )
        return await cur.fetchone()

    # ============================================================
    # GIVEAWAYS
    # ============================================================

    async def create_giveaway(
        self,
        guild_id,
        channel_id,
        message_id,
        prize,
        winner_count,
        host_id,
        end_time,
    ):
        await self.conn.execute(
            "INSERT INTO giveaways "
            "(guild_id, channel_id, message_id, prize, "
            "winner_count, host_id, end_time) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                guild_id,
                channel_id,
                message_id,
                prize,
                winner_count,
                host_id,
                end_time,
            ),
        )
        await self.conn.commit()

    async def get_giveaway(self, message_id):
        cur = await self.conn.execute(
            "SELECT * FROM giveaways WHERE message_id = ?",
            (message_id,),
        )
        return await cur.fetchone()

    async def get_active_giveaways(self):
        cur = await self.conn.execute(
            "SELECT * FROM giveaways WHERE ended = 0"
        )
        return await cur.fetchall()

    async def get_active_giveaways_for_guild(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM giveaways "
            "WHERE ended = 0 AND guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    async def edit_giveaway(self, message_id, **fields):
        if not fields:
            return

        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [message_id]

        await self.conn.execute(
            f"UPDATE giveaways SET {cols} WHERE message_id = ?",
            values,
        )
        await self.conn.commit()

    async def delete_giveaway(self, message_id):
        await self.conn.execute(
            "DELETE FROM giveaway_entries "
            "WHERE giveaway_id = "
            "(SELECT id FROM giveaways WHERE message_id = ?)",
            (message_id,),
        )

        await self.conn.execute(
            "DELETE FROM giveaways WHERE message_id = ?",
            (message_id,),
        )

        await self.conn.commit()

    async def end_giveaway(self, message_id):
        await self.conn.execute(
            "UPDATE giveaways SET ended = 1 "
            "WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()

    async def add_giveaway_entry(self, giveaway_id, user_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO giveaway_entries "
            "(giveaway_id, user_id) VALUES (?, ?)",
            (giveaway_id, user_id),
        )
        await self.conn.commit()

    async def remove_giveaway_entry(self, giveaway_id, user_id):
        await self.conn.execute(
            "DELETE FROM giveaway_entries "
            "WHERE giveaway_id = ? AND user_id = ?",
            (giveaway_id, user_id),
        )
        await self.conn.commit()

    async def get_giveaway_entrants(self, giveaway_id):
        cur = await self.conn.execute(
            "SELECT user_id FROM giveaway_entries "
            "WHERE giveaway_id = ?",
            (giveaway_id,),
        )
        rows = await cur.fetchall()

        return [row["user_id"] for row in rows]

    async def has_entered_giveaway(self, giveaway_id, user_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM giveaway_entries "
            "WHERE giveaway_id = ? AND user_id = ?",
            (giveaway_id, user_id),
        )
        return (await cur.fetchone()) is not None

    # ============================================================
    # VOICEMASTER
    # ============================================================

    async def add_voicemaster_channel(
        self,
        channel_id,
        guild_id,
        owner_id,
    ):
        await self.conn.execute(
            "INSERT INTO voicemaster_channels "
            "(channel_id, guild_id, owner_id) "
            "VALUES (?, ?, ?)",
            (
                channel_id,
                guild_id,
                owner_id,
            ),
        )
        await self.conn.commit()

    async def remove_voicemaster_channel(self, channel_id):
        await self.conn.execute(
            "DELETE FROM voicemaster_channels "
            "WHERE channel_id = ?",
            (channel_id,),
        )
        await self.conn.commit()

    async def get_voicemaster_channel(self, channel_id):
        cur = await self.conn.execute(
            "SELECT * FROM voicemaster_channels "
            "WHERE channel_id = ?",
            (channel_id,),
        )
        return await cur.fetchone()

    # ============================================================
    # ANTINUKE
    # ============================================================

    async def get_antinuke_config(self, guild_id: int):
        cur = await self.conn.execute(
            "SELECT * FROM antinuke_config "
            "WHERE guild_id = ?",
            (guild_id,),
        )

        row = await cur.fetchone()

        if row is None:
            # Explicit zeros, not just the bare INSERT relying on each
            # column's own DEFAULT — a couple of these columns were
            # originally added with DEFAULT 1 and a column's default can't
            # be changed in SQLite without a table rebuild, so a brand new
            # guild would otherwise still inherit "enabled" for those.
            await self.conn.execute(
                "INSERT OR IGNORE INTO antinuke_config "
                "(guild_id, enabled, vanity, botadd, ban, kick, role, channel, permguard) "
                "VALUES (?, 0, 0, 0, 0, 0, 0, 0, 0)",
                (guild_id,),
            )
            await self.conn.commit()

            cur = await self.conn.execute(
                "SELECT * FROM antinuke_config "
                "WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cur.fetchone()

        return row

    async def set_antinuke_config(self, guild_id: int, **fields):
        if not fields:
            return

        await self.get_antinuke_config(guild_id)

        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [guild_id]

        await self.conn.execute(
            f"UPDATE antinuke_config SET {cols} "
            "WHERE guild_id = ?",
            values,
        )
        await self.conn.commit()

    async def antinuke_whitelist_add(self, guild_id, user_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO antinuke_whitelist "
            "(guild_id, user_id) VALUES (?, ?)",
            (guild_id, user_id),
        )
        await self.conn.commit()

    async def antinuke_whitelist_remove(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM antinuke_whitelist "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    async def antinuke_whitelist_list(self, guild_id):
        cur = await self.conn.execute(
            "SELECT user_id FROM antinuke_whitelist "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()

        return [row["user_id"] for row in rows]

    async def antinuke_is_whitelisted(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM antinuke_whitelist "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return (await cur.fetchone()) is not None

    # ============================================================
    # ANTIRAID
    # ============================================================

    async def get_antiraid_config(self, guild_id: int):
        cur = await self.conn.execute(
            "SELECT * FROM antiraid_config "
            "WHERE guild_id = ?",
            (guild_id,),
        )

        row = await cur.fetchone()

        if row is None:
            # Explicit zeros, not just the bare INSERT relying on each
            # column's own DEFAULT — "massjoin" and "selfbot" were originally
            # added with DEFAULT 1 and a column's default can't be changed in
            # SQLite without a table rebuild, so a brand new guild would
            # otherwise still inherit those as "enabled".
            await self.conn.execute(
                "INSERT OR IGNORE INTO antiraid_config "
                "(guild_id, enabled, massjoin, username, dehoist, massmention, "
                "unverifiedbot, avatar, selfbot, raid_mode) "
                "VALUES (?, 0, 0, 0, 0, 0, 0, 0, 0, 0)",
                (guild_id,),
            )
            await self.conn.commit()

            cur = await self.conn.execute(
                "SELECT * FROM antiraid_config "
                "WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cur.fetchone()

        return row

    async def set_antiraid_config(self, guild_id: int, **fields):
        if not fields:
            return

        await self.get_antiraid_config(guild_id)

        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [guild_id]

        await self.conn.execute(
            f"UPDATE antiraid_config SET {cols} "
            "WHERE guild_id = ?",
            values,
        )
        await self.conn.commit()

    async def antiraid_whitelist_add(self, guild_id, user_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO antiraid_whitelist "
            "(guild_id, user_id) VALUES (?, ?)",
            (guild_id, user_id),
        )
        await self.conn.commit()

    async def antiraid_whitelist_remove(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM antiraid_whitelist "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    async def antiraid_whitelist_list(self, guild_id):
        cur = await self.conn.execute(
            "SELECT user_id FROM antiraid_whitelist "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()

        return [row["user_id"] for row in rows]

    async def antiraid_is_whitelisted(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM antiraid_whitelist "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return (await cur.fetchone()) is not None


    # ============================================================
    # GUARD ADMINS / SNAPSHOTS / CASES / FEEDS (batch 3)
    # ============================================================

    async def guard_admin_add(self, guild_id, user_id, scope):
        await self.conn.execute(
            "INSERT OR IGNORE INTO guard_admins (guild_id, user_id, scope) VALUES (?, ?, ?)",
            (guild_id, user_id, scope),
        )
        await self.conn.commit()

    async def guard_admin_remove(self, guild_id, user_id, scope):
        await self.conn.execute(
            "DELETE FROM guard_admins WHERE guild_id = ? AND user_id = ? AND scope = ?",
            (guild_id, user_id, scope),
        )
        await self.conn.commit()

    async def guard_admin_list(self, guild_id, scope):
        cur = await self.conn.execute(
            "SELECT user_id FROM guard_admins WHERE guild_id = ? AND scope = ?",
            (guild_id, scope),
        )
        return [r["user_id"] for r in await cur.fetchall()]

    async def guard_is_admin(self, guild_id, user_id, scope):
        cur = await self.conn.execute(
            "SELECT 1 FROM guard_admins WHERE guild_id = ? AND user_id = ? AND scope = ?",
            (guild_id, user_id, scope),
        )
        return (await cur.fetchone()) is not None

    async def snapshot_add(self, guild_id, kind, name, data_json):
        import time as _t
        await self.conn.execute(
            "INSERT INTO antinuke_snapshots (guild_id, kind, name, data, created_at) VALUES (?, ?, ?, ?, ?)",
            (guild_id, kind, name, data_json, int(_t.time())),
        )
        await self.conn.execute(
            "DELETE FROM antinuke_snapshots WHERE guild_id = ? AND id NOT IN "
            "(SELECT id FROM antinuke_snapshots WHERE guild_id = ? ORDER BY id DESC LIMIT 50)",
            (guild_id, guild_id),
        )
        await self.conn.commit()

    async def snapshot_list(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM antinuke_snapshots WHERE guild_id = ? ORDER BY id DESC",
            (guild_id,),
        )
        return await cur.fetchall()

    async def snapshot_delete(self, snap_id):
        await self.conn.execute("DELETE FROM antinuke_snapshots WHERE id = ?", (snap_id,))
        await self.conn.commit()

    async def reset_antinuke(self, guild_id):
        for t in ("antinuke_config", "antinuke_whitelist", "antinuke_snapshots"):
            await self.conn.execute(f"DELETE FROM {t} WHERE guild_id = ?", (guild_id,))
        await self.conn.execute("DELETE FROM guard_admins WHERE guild_id = ? AND scope = 'antinuke'", (guild_id,))
        await self.conn.commit()

    async def reset_antiraid(self, guild_id):
        for t in ("antiraid_config", "antiraid_whitelist"):
            await self.conn.execute(f"DELETE FROM {t} WHERE guild_id = ?", (guild_id,))
        await self.conn.execute("DELETE FROM guard_admins WHERE guild_id = ? AND scope = 'antiraid'", (guild_id,))
        await self.conn.commit()

    # ---- cases ----

    async def case_add(self, guild_id, user_id, moderator_id, action, reason):
        import time as _t
        cur = await self.conn.execute(
            "SELECT COALESCE(MAX(case_no), 0) + 1 AS n FROM mod_cases WHERE guild_id = ?",
            (guild_id,),
        )
        n = (await cur.fetchone())["n"]
        await self.conn.execute(
            "INSERT INTO mod_cases (guild_id, case_no, user_id, moderator_id, action, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (guild_id, n, user_id, moderator_id, action, reason, int(_t.time())),
        )
        await self.conn.commit()
        return n

    async def case_get(self, guild_id, case_no):
        cur = await self.conn.execute(
            "SELECT * FROM mod_cases WHERE guild_id = ? AND case_no = ?", (guild_id, case_no)
        )
        return await cur.fetchone()

    async def case_update_reason(self, guild_id, case_no, reason):
        await self.conn.execute(
            "UPDATE mod_cases SET reason = ? WHERE guild_id = ? AND case_no = ?",
            (reason, guild_id, case_no),
        )
        await self.conn.commit()

    async def case_remove(self, guild_id, case_no):
        await self.conn.execute("DELETE FROM mod_cases WHERE guild_id = ? AND case_no = ?", (guild_id, case_no))
        await self.conn.execute("DELETE FROM case_proof WHERE guild_id = ? AND case_no = ?", (guild_id, case_no))
        await self.conn.commit()

    async def case_reset(self, guild_id):
        await self.conn.execute("DELETE FROM mod_cases WHERE guild_id = ?", (guild_id,))
        await self.conn.execute("DELETE FROM case_proof WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()

    async def cases_for_user(self, guild_id, user_id, limit=50):
        cur = await self.conn.execute(
            "SELECT * FROM mod_cases WHERE guild_id = ? AND user_id = ? ORDER BY case_no DESC LIMIT ?",
            (guild_id, user_id, limit),
        )
        return await cur.fetchall()

    async def cases_by_mod(self, guild_id, moderator_id, limit=50):
        cur = await self.conn.execute(
            "SELECT * FROM mod_cases WHERE guild_id = ? AND moderator_id = ? ORDER BY case_no DESC LIMIT ?",
            (guild_id, moderator_id, limit),
        )
        return await cur.fetchall()

    async def case_last(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM mod_cases WHERE guild_id = ? ORDER BY case_no DESC LIMIT 1", (guild_id,)
        )
        return await cur.fetchone()

    async def proof_add(self, guild_id, case_no, url):
        await self.conn.execute(
            "INSERT INTO case_proof (guild_id, case_no, url) VALUES (?, ?, ?)", (guild_id, case_no, url)
        )
        await self.conn.commit()

    async def proof_list(self, guild_id, case_no):
        cur = await self.conn.execute(
            "SELECT id, url FROM case_proof WHERE guild_id = ? AND case_no = ? ORDER BY id",
            (guild_id, case_no),
        )
        return await cur.fetchall()

    async def proof_remove(self, guild_id, case_no, index):
        rows = await self.proof_list(guild_id, case_no)
        if index < 1 or index > len(rows):
            return False
        await self.conn.execute("DELETE FROM case_proof WHERE id = ?", (rows[index - 1]["id"],))
        await self.conn.commit()
        return True

    # ---- warn punishments ----

    async def warn_punish_set(self, guild_id, count, action, minutes=0):
        await self.conn.execute(
            "INSERT OR REPLACE INTO warn_punish (guild_id, count, action, minutes) VALUES (?, ?, ?, ?)",
            (guild_id, count, action, minutes),
        )
        await self.conn.commit()

    async def warn_punish_remove(self, guild_id, count):
        await self.conn.execute("DELETE FROM warn_punish WHERE guild_id = ? AND count = ?", (guild_id, count))
        await self.conn.commit()

    async def warn_punish_list(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM warn_punish WHERE guild_id = ? ORDER BY count", (guild_id,)
        )
        return await cur.fetchall()

    async def count_warnings(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT COUNT(*) AS n FROM warnings WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        return (await cur.fetchone())["n"]

    # ---- role backups ----

    async def role_backup_save(self, guild_id, user_id, role_ids_json):
        await self.conn.execute(
            "INSERT OR REPLACE INTO role_backups (guild_id, user_id, role_ids) VALUES (?, ?, ?)",
            (guild_id, user_id, role_ids_json),
        )
        await self.conn.commit()

    async def role_backup_get(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT role_ids FROM role_backups WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        r = await cur.fetchone()
        return r["role_ids"] if r else None

    # ---- tickets extras ----

    async def ticket_by_channel(self, channel_id):
        cur = await self.conn.execute("SELECT * FROM tickets WHERE channel_id = ?", (channel_id,))
        return await cur.fetchone()

    async def ticket_update(self, channel_id, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE tickets SET {cols} WHERE channel_id = ?", list(fields.values()) + [channel_id]
        )
        await self.conn.commit()

    async def ticket_list(self, guild_id, status="open"):
        cur = await self.conn.execute(
            "SELECT * FROM tickets WHERE guild_id = ? AND status = ? ORDER BY id DESC LIMIT 50",
            (guild_id, status),
        )
        return await cur.fetchall()

    async def ticket_stats(self, guild_id):
        cur = await self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM tickets WHERE guild_id = ? GROUP BY status", (guild_id,)
        )
        return {r["status"]: r["n"] for r in await cur.fetchall()}

    async def ticket_bl_add(self, guild_id, user_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO ticket_blacklist (guild_id, user_id) VALUES (?, ?)", (guild_id, user_id)
        )
        await self.conn.commit()

    async def ticket_bl_remove(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM ticket_blacklist WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        await self.conn.commit()

    async def ticket_bl_list(self, guild_id):
        cur = await self.conn.execute("SELECT user_id FROM ticket_blacklist WHERE guild_id = ?", (guild_id,))
        return [r["user_id"] for r in await cur.fetchall()]

    async def ticket_staff_add(self, guild_id, role_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO ticket_staff (guild_id, role_id) VALUES (?, ?)", (guild_id, role_id)
        )
        await self.conn.commit()

    async def ticket_staff_remove(self, guild_id, role_id):
        await self.conn.execute(
            "DELETE FROM ticket_staff WHERE guild_id = ? AND role_id = ?", (guild_id, role_id)
        )
        await self.conn.commit()

    async def ticket_staff_list(self, guild_id):
        cur = await self.conn.execute("SELECT role_id FROM ticket_staff WHERE guild_id = ?", (guild_id,))
        return [r["role_id"] for r in await cur.fetchall()]

    # ---- feeds ----

    async def feed_add(self, guild_id, channel_id, kind, url):
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO feeds (guild_id, channel_id, kind, url) VALUES (?, ?, ?, ?)",
            (guild_id, channel_id, kind, url),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def feed_remove(self, guild_id, feed_id):
        cur = await self.conn.execute("DELETE FROM feeds WHERE guild_id = ? AND id = ?", (guild_id, feed_id))
        await self.conn.commit()
        return cur.rowcount > 0

    async def feed_list(self, guild_id=None):
        if guild_id is None:
            cur = await self.conn.execute("SELECT * FROM feeds")
        else:
            cur = await self.conn.execute("SELECT * FROM feeds WHERE guild_id = ?", (guild_id,))
        return await cur.fetchall()

    async def feed_set_last(self, feed_id, last_id):
        await self.conn.execute("UPDATE feeds SET last_id = ? WHERE id = ?", (last_id, feed_id))
        await self.conn.commit()


    # ---- filter extras (batch 4) ----

    async def clear_guild_filter_words(self, guild_id):
        cur = await self.conn.execute("DELETE FROM guild_filter_words WHERE guild_id = ?", (guild_id,))
        await self.conn.execute("DELETE FROM filter_word_actions WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()
        return cur.rowcount

    async def get_filter_exempt_users(self, guild_id):
        cur = await self.conn.execute(
            "SELECT target_id FROM filter_exempt WHERE guild_id = ? AND kind = 'user'", (guild_id,)
        )
        return {r["target_id"] for r in await cur.fetchall()}

    # ---- antiraid username words ----

    async def antiraid_word_add(self, guild_id, word):
        await self.conn.execute(
            "INSERT OR IGNORE INTO antiraid_words (guild_id, word) VALUES (?, ?)", (guild_id, word.lower())
        )
        await self.conn.commit()

    async def antiraid_word_remove(self, guild_id, word):
        cur = await self.conn.execute(
            "DELETE FROM antiraid_words WHERE guild_id = ? AND word = ?", (guild_id, word.lower())
        )
        await self.conn.commit()
        return cur.rowcount

    async def antiraid_words(self, guild_id):
        cur = await self.conn.execute("SELECT word FROM antiraid_words WHERE guild_id = ?", (guild_id,))
        return [r["word"] for r in await cur.fetchall()]

    # ============================================================
    # FILTER
    # ============================================================

    async def get_filter_config(self, guild_id: int):
        cur = await self.conn.execute(
            "SELECT * FROM filter_config "
            "WHERE guild_id = ?",
            (guild_id,),
        )

        row = await cur.fetchone()

        if row is None:
            await self.conn.execute(
                "INSERT OR IGNORE INTO filter_config "
                "(guild_id, use_global_words) VALUES (?, 0)",
                (guild_id,),
            )
            await self.conn.commit()

            cur = await self.conn.execute(
                "SELECT * FROM filter_config "
                "WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cur.fetchone()

        return row

    async def set_filter_config(self, guild_id: int, **fields):
        if not fields:
            return

        await self.get_filter_config(guild_id)

        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [guild_id]

        await self.conn.execute(
            f"UPDATE filter_config SET {cols} "
            "WHERE guild_id = ?",
            values,
        )
        await self.conn.commit()

    async def add_filter_word(self, guild_id, word):
        await self.conn.execute(
            "INSERT INTO filter_words (guild_id, word) "
            "VALUES (?, ?)",
            (guild_id, word.lower()),
        )
        await self.conn.commit()

    async def remove_filter_word(self, guild_id, word):
        await self.conn.execute(
            "DELETE FROM filter_words "
            "WHERE guild_id = ? AND word = ?",
            (guild_id, word.lower()),
        )
        await self.conn.commit()

    async def get_filter_words(self, guild_id):
        cur = await self.conn.execute(
            "SELECT word FROM filter_words WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()

        return [row["word"] for row in rows]

    # ---------- per-server blocked words ----------

    async def add_guild_filter_word(self, guild_id, word):
        await self.conn.execute(
            "INSERT OR IGNORE INTO guild_filter_words (guild_id, word) "
            "VALUES (?, ?)",
            (guild_id, word.lower()),
        )
        await self.conn.commit()

    async def remove_guild_filter_word(self, guild_id, word):
        cur = await self.conn.execute(
            "DELETE FROM guild_filter_words "
            "WHERE guild_id = ? AND word = ?",
            (guild_id, word.lower()),
        )
        await self.conn.execute(
            "DELETE FROM filter_word_actions WHERE guild_id = ? AND word = ?",
            (guild_id, word.lower()),
        )
        await self.conn.commit()
        return cur.rowcount

    # ---------- per-word punishments ----------

    async def set_word_action(self, guild_id, word, action, minutes=None):
        await self.conn.execute(
            "INSERT INTO filter_word_actions (guild_id, word, action, minutes) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id, word) DO UPDATE SET action = excluded.action, minutes = excluded.minutes",
            (guild_id, word.lower(), action, minutes),
        )
        await self.conn.commit()

    async def clear_word_action(self, guild_id, word):
        cur = await self.conn.execute(
            "DELETE FROM filter_word_actions WHERE guild_id = ? AND word = ?",
            (guild_id, word.lower()),
        )
        await self.conn.commit()
        return cur.rowcount

    async def get_word_actions(self, guild_id):
        cur = await self.conn.execute(
            "SELECT word, action, minutes FROM filter_word_actions WHERE guild_id = ?",
            (guild_id,),
        )
        return {r["word"]: (r["action"], r["minutes"]) for r in await cur.fetchall()}

    async def get_guild_filter_words(self, guild_id):
        cur = await self.conn.execute(
            "SELECT word FROM guild_filter_words WHERE guild_id = ?",
            (guild_id,),
        )
        return [row["word"] for row in await cur.fetchall()]

    # ---------- filter exemptions (channels / roles) ----------

    async def toggle_filter_exempt(self, guild_id, kind, target_id):
        """Add the exemption if missing, remove it if present. Returns True if now exempt."""
        cur = await self.conn.execute(
            "DELETE FROM filter_exempt "
            "WHERE guild_id = ? AND kind = ? AND target_id = ?",
            (guild_id, kind, target_id),
        )
        if cur.rowcount:
            await self.conn.commit()
            return False
        await self.conn.execute(
            "INSERT INTO filter_exempt (guild_id, kind, target_id) VALUES (?, ?, ?)",
            (guild_id, kind, target_id),
        )
        await self.conn.commit()
        return True

    async def get_filter_exempt(self, guild_id):
        """Returns (channel_ids, role_ids) as sets."""
        cur = await self.conn.execute(
            "SELECT kind, target_id FROM filter_exempt WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()
        return (
            {r["target_id"] for r in rows if r["kind"] == "channel"},
            {r["target_id"] for r in rows if r["kind"] == "role"},
        )

    # ============================================================
    # AUTOROLE
    # ============================================================

    async def add_autorole(self, guild_id, role_id, kind="human", duration=None):
        await self.conn.execute(
            "INSERT OR REPLACE INTO autoroles (guild_id, role_id, kind, duration) VALUES (?, ?, ?, ?)",
            (guild_id, role_id, kind, duration),
        )
        await self.conn.commit()

    async def remove_autorole(self, guild_id, role_id):
        cur = await self.conn.execute(
            "DELETE FROM autoroles WHERE guild_id = ? AND role_id = ?", (guild_id, role_id)
        )
        await self.conn.commit()
        return cur.rowcount

    async def get_autoroles(self, guild_id):
        cur = await self.conn.execute(
            "SELECT role_id, kind, duration FROM autoroles WHERE guild_id = ?", (guild_id,)
        )
        return await cur.fetchall()

    async def clear_autoroles(self, guild_id):
        await self.conn.execute("DELETE FROM autoroles WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()

    async def add_temp_role(self, guild_id, user_id, role_id, remove_at):
        await self.conn.execute(
            "INSERT INTO temp_roles (guild_id, user_id, role_id, remove_at) VALUES (?, ?, ?, ?)",
            (guild_id, user_id, role_id, remove_at),
        )
        await self.conn.commit()

    async def get_due_temp_roles(self, now):
        cur = await self.conn.execute("SELECT * FROM temp_roles WHERE remove_at <= ?", (now,))
        return await cur.fetchall()

    async def delete_temp_role(self, row_id):
        await self.conn.execute("DELETE FROM temp_roles WHERE id = ?", (row_id,))
        await self.conn.commit()

    # ============================================================
    # LEVELS
    # ============================================================

    async def get_level_config(self, guild_id):
        await self.conn.execute("INSERT OR IGNORE INTO level_config (guild_id) VALUES (?)", (guild_id,))
        cur = await self.conn.execute("SELECT * FROM level_config WHERE guild_id = ?", (guild_id,))
        return await cur.fetchone()

    async def set_level_config(self, guild_id, **fields):
        await self.get_level_config(guild_id)
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE level_config SET {cols} WHERE guild_id = ?", [*fields.values(), guild_id]
        )
        await self.conn.commit()

    async def add_xp(self, guild_id, user_id, kind, amount):
        """Add (or subtract) XP, never going below 0. Returns (old_xp, new_xp)."""
        old = await self.get_xp(guild_id, user_id, kind)
        new = max(0, old + amount)
        await self.set_xp(guild_id, user_id, kind, new)
        return old, new

    async def set_xp(self, guild_id, user_id, kind, xp):
        await self.conn.execute(
            "INSERT INTO level_xp (guild_id, user_id, kind, xp) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id, kind) DO UPDATE SET xp = excluded.xp",
            (guild_id, user_id, kind, max(0, int(xp))),
        )
        await self.conn.commit()

    async def get_xp(self, guild_id, user_id, kind):
        cur = await self.conn.execute(
            "SELECT xp FROM level_xp WHERE guild_id = ? AND user_id = ? AND kind = ?",
            (guild_id, user_id, kind),
        )
        row = await cur.fetchone()
        return row["xp"] if row else 0

    async def get_xp_rank(self, guild_id, user_id, kind):
        """1-based position of a user on the leaderboard, or None if they have no XP."""
        xp = await self.get_xp(guild_id, user_id, kind)
        if xp <= 0:
            return None
        cur = await self.conn.execute(
            "SELECT COUNT(*) AS n FROM level_xp WHERE guild_id = ? AND kind = ? AND xp > ?",
            (guild_id, kind, xp),
        )
        return (await cur.fetchone())["n"] + 1

    async def get_xp_leaderboard(self, guild_id, kind, limit=50):
        cur = await self.conn.execute(
            "SELECT user_id, xp FROM level_xp WHERE guild_id = ? AND kind = ? AND xp > 0 "
            "ORDER BY xp DESC LIMIT ?",
            (guild_id, kind, limit),
        )
        return await cur.fetchall()

    async def delete_xp_user(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM level_xp WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        await self.conn.commit()

    async def reset_all_xp(self, guild_id):
        await self.conn.execute("DELETE FROM level_xp WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()

    async def get_xp_user_ids(self, guild_id):
        cur = await self.conn.execute(
            "SELECT DISTINCT user_id FROM level_xp WHERE guild_id = ?", (guild_id,)
        )
        return [r["user_id"] for r in await cur.fetchall()]

    async def set_level_role(self, guild_id, level, role_id):
        await self.conn.execute(
            "INSERT OR REPLACE INTO level_roles (guild_id, level, role_id) VALUES (?, ?, ?)",
            (guild_id, level, role_id),
        )
        await self.conn.commit()

    async def remove_level_role(self, guild_id, level):
        cur = await self.conn.execute(
            "DELETE FROM level_roles WHERE guild_id = ? AND level = ?", (guild_id, level)
        )
        await self.conn.commit()
        return cur.rowcount

    async def get_level_roles(self, guild_id):
        cur = await self.conn.execute(
            "SELECT level, role_id FROM level_roles WHERE guild_id = ? ORDER BY level", (guild_id,)
        )
        return await cur.fetchall()

    # ============================================================
    # TAGS
    # ============================================================

    async def set_tag(self, guild_id, name, content, author_id):
        await self.conn.execute(
            "INSERT OR REPLACE INTO tags (guild_id, name, content, author_id) VALUES (?, ?, ?, ?)",
            (guild_id, name.lower(), content, author_id),
        )
        await self.conn.commit()

    async def get_tag(self, guild_id, name):
        cur = await self.conn.execute(
            "SELECT * FROM tags WHERE guild_id = ? AND name = ?", (guild_id, name.lower())
        )
        return await cur.fetchone()

    async def delete_tag(self, guild_id, name):
        cur = await self.conn.execute(
            "DELETE FROM tags WHERE guild_id = ? AND name = ?", (guild_id, name.lower())
        )
        await self.conn.commit()
        return cur.rowcount

    async def list_tags(self, guild_id):
        cur = await self.conn.execute(
            "SELECT name FROM tags WHERE guild_id = ? ORDER BY name", (guild_id,)
        )
        return [r["name"] for r in await cur.fetchall()]

    # ============================================================
    # IMMUNE (protected from moderation) + AUTOTHREAD
    # ============================================================

    async def add_immune(self, guild_id, target_id, kind):
        await self.conn.execute(
            "INSERT OR REPLACE INTO immune (guild_id, target_id, kind) VALUES (?, ?, ?)",
            (guild_id, target_id, kind),
        )
        await self.conn.commit()

    async def remove_immune(self, guild_id, target_id):
        cur = await self.conn.execute(
            "DELETE FROM immune WHERE guild_id = ? AND target_id = ?", (guild_id, target_id)
        )
        await self.conn.commit()
        return cur.rowcount

    async def clear_immune(self, guild_id):
        await self.conn.execute("DELETE FROM immune WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()

    async def get_immune(self, guild_id=None):
        if guild_id is None:
            cur = await self.conn.execute("SELECT guild_id, target_id, kind FROM immune")
        else:
            cur = await self.conn.execute(
                "SELECT guild_id, target_id, kind FROM immune WHERE guild_id = ?", (guild_id,)
            )
        return await cur.fetchall()

    async def toggle_autothread(self, guild_id, channel_id):
        cur = await self.conn.execute(
            "DELETE FROM autothreads WHERE guild_id = ? AND channel_id = ?", (guild_id, channel_id)
        )
        if cur.rowcount:
            await self.conn.commit()
            return False
        await self.conn.execute(
            "INSERT INTO autothreads (guild_id, channel_id) VALUES (?, ?)", (guild_id, channel_id)
        )
        await self.conn.commit()
        return True

    async def get_autothreads(self, guild_id):
        cur = await self.conn.execute(
            "SELECT channel_id FROM autothreads WHERE guild_id = ?", (guild_id,)
        )
        return [r["channel_id"] for r in await cur.fetchall()]

    # ============================================================
    # STAFF ROLES
    # ============================================================

    async def add_staff_role(self, guild_id, role_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO staff_roles "
            "(guild_id, role_id) VALUES (?, ?)",
            (guild_id, role_id),
        )
        await self.conn.commit()

    async def remove_staff_role(self, guild_id, role_id):
        await self.conn.execute(
            "DELETE FROM staff_roles "
            "WHERE guild_id = ? AND role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.commit()

    async def list_staff_roles(self, guild_id):
        cur = await self.conn.execute(
            "SELECT role_id FROM staff_roles "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()

        return [row["role_id"] for row in rows]

    async def is_staff_member(self, guild_id, member) -> bool:
        """True if member has Manage Server/Admin or a configured staff role."""
        if (
            member.guild_permissions.administrator
            or member.guild_permissions.manage_guild
        ):
            return True

        staff_roles = await self.list_staff_roles(guild_id)

        return any(role.id in staff_roles for role in member.roles)

    # ============================================================
    # TEMP BANS
    # ============================================================

    async def add_temp_ban(self, guild_id, user_id, unban_time):
        await self.conn.execute(
            "INSERT INTO temp_bans "
            "(guild_id, user_id, unban_time) "
            "VALUES (?, ?, ?)",
            (
                guild_id,
                user_id,
                unban_time,
            ),
        )
        await self.conn.commit()

    async def get_expired_temp_bans(self, now: int):
        cur = await self.conn.execute(
            "SELECT * FROM temp_bans "
            "WHERE unban_time <= ?",
            (now,),
        )
        return await cur.fetchall()

    async def remove_temp_ban(self, temp_ban_id):
        await self.conn.execute(
            "DELETE FROM temp_bans WHERE id = ?",
            (temp_ban_id,),
        )
        await self.conn.commit()

    # ============================================================
    # HARDBANS
    # ============================================================

    async def add_hardban(self, guild_id, user_id, reason):
        await self.conn.execute(
            "INSERT OR REPLACE INTO hardbans "
            "(guild_id, user_id, reason) "
            "VALUES (?, ?, ?)",
            (
                guild_id,
                user_id,
                reason,
            ),
        )
        await self.conn.commit()

    async def remove_hardban(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM hardbans "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    async def get_hardbans(self, guild_id):
        cur = await self.conn.execute(
            "SELECT user_id, reason FROM hardbans "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    async def clear_hardbans(self, guild_id):
        cur = await self.conn.execute("DELETE FROM hardbans WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()
        return cur.rowcount

    async def is_hardbanned(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM hardbans "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return (await cur.fetchone()) is not None

    # ============================================================
    # JAIL
    # ============================================================

    async def set_jailed(
        self,
        guild_id,
        user_id,
        previous_roles_csv,
        jail_until=None,
    ):
        await self.conn.execute(
            "INSERT OR REPLACE INTO jailed_members "
            "(guild_id, user_id, previous_roles, jail_until) "
            "VALUES (?, ?, ?, ?)",
            (
                guild_id,
                user_id,
                previous_roles_csv,
                jail_until,
            ),
        )
        await self.conn.commit()

    async def get_jailed(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM jailed_members "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return await cur.fetchone()

    async def remove_jailed(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM jailed_members "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    # ============================================================
    # COMMAND ALIASES
    # ============================================================

    async def add_alias(self, guild_id, alias, command):
        await self.conn.execute(
            "INSERT OR REPLACE INTO command_aliases "
            "(guild_id, alias, command) VALUES (?, ?, ?)",
            (
                guild_id,
                alias.lower(),
                command,
            ),
        )
        await self.conn.commit()

    async def remove_alias(self, guild_id, alias):
        await self.conn.execute(
            "DELETE FROM command_aliases "
            "WHERE guild_id = ? AND alias = ?",
            (guild_id, alias.lower()),
        )
        await self.conn.commit()

    async def get_alias(self, guild_id, alias):
        cur = await self.conn.execute(
            "SELECT command FROM command_aliases "
            "WHERE guild_id = ? AND alias = ?",
            (guild_id, alias.lower()),
        )

        row = await cur.fetchone()

        return row["command"] if row else None

    async def list_aliases(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM command_aliases "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    # ============================================================
    # AFK
    # ============================================================

    async def set_afk(
        self,
        guild_id,
        user_id,
        reason,
        set_at,
    ):
        await self.conn.execute(
            "INSERT OR REPLACE INTO afk_status "
            "(guild_id, user_id, reason, set_at) "
            "VALUES (?, ?, ?, ?)",
            (
                guild_id,
                user_id,
                reason,
                set_at,
            ),
        )
        await self.conn.commit()

    async def get_afk(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM afk_status "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return await cur.fetchone()

    async def remove_afk(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM afk_status "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    # ============================================================
    # STARBOARD IGNORE
    # ============================================================

    async def starboard_ignore_add(self, guild_id, channel_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO starboard_ignored "
            "(guild_id, channel_id) VALUES (?, ?)",
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def starboard_ignore_remove(self, guild_id, channel_id):
        await self.conn.execute(
            "DELETE FROM starboard_ignored "
            "WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def starboard_ignore_list(self, guild_id):
        cur = await self.conn.execute(
            "SELECT channel_id FROM starboard_ignored "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()

        return [row["channel_id"] for row in rows]

    async def is_starboard_ignored(self, guild_id, channel_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM starboard_ignored "
            "WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )
        return (await cur.fetchone()) is not None

    # ============================================================
    # BOOSTER ROLES
    # ============================================================

    async def set_booster_role(self, guild_id, user_id, role_id):
        await self.conn.execute(
            "INSERT OR REPLACE INTO booster_roles "
            "(guild_id, user_id, role_id) VALUES (?, ?, ?)",
            (
                guild_id,
                user_id,
                role_id,
            ),
        )
        await self.conn.commit()

    async def get_booster_role(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM booster_roles "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return await cur.fetchone()

    async def remove_booster_role(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM booster_roles "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    async def list_booster_roles(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM booster_roles "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    # ============================================================
    # VANITY
    # ============================================================

    async def vanity_role_add(self, guild_id, role_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO vanity_roles "
            "(guild_id, role_id) VALUES (?, ?)",
            (guild_id, role_id),
        )
        await self.conn.commit()

    async def vanity_role_remove(self, guild_id, role_id):
        await self.conn.execute(
            "DELETE FROM vanity_roles "
            "WHERE guild_id = ? AND role_id = ?",
            (guild_id, role_id),
        )
        await self.conn.commit()

    async def vanity_role_list(self, guild_id):
        cur = await self.conn.execute(
            "SELECT role_id FROM vanity_roles "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()

        return [row["role_id"] for row in rows]

    async def vanity_member_has(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM vanity_members "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return (await cur.fetchone()) is not None

    async def vanity_member_set(self, guild_id, user_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO vanity_members "
            "(guild_id, user_id) VALUES (?, ?)",
            (guild_id, user_id),
        )
        await self.conn.commit()

    async def vanity_member_clear(self, guild_id, user_id):
        await self.conn.execute(
            "DELETE FROM vanity_members "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()

    # ---------- family system ----------

    async def get_spouse(self, user_id: int):
        cur = await self.conn.execute(
            "SELECT user_a, user_b FROM marriages WHERE user_a = ? OR user_b = ?",
            (user_id, user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return row["user_b"] if row["user_a"] == user_id else row["user_a"]

    async def create_marriage(self, user_a: int, user_b: int):
        a, b = sorted((user_a, user_b))
        await self.conn.execute(
            "INSERT INTO marriages (user_a, user_b, married_at) VALUES (?, ?, ?)",
            (a, b, int(time.time())),
        )
        await self.conn.commit()

    async def remove_marriage(self, user_id: int):
        await self.conn.execute(
            "DELETE FROM marriages WHERE user_a = ? OR user_b = ?",
            (user_id, user_id),
        )
        await self.conn.commit()

    async def get_parent(self, child_id: int):
        cur = await self.conn.execute(
            "SELECT parent_id FROM adoptions WHERE child_id = ?", (child_id,)
        )
        row = await cur.fetchone()
        return row["parent_id"] if row else None

    async def get_children(self, parent_id: int) -> list:
        cur = await self.conn.execute(
            "SELECT child_id FROM adoptions WHERE parent_id = ?", (parent_id,)
        )
        return [row["child_id"] for row in await cur.fetchall()]

    async def count_children(self, parent_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT COUNT(*) AS c FROM adoptions WHERE parent_id = ?", (parent_id,)
        )
        row = await cur.fetchone()
        return row["c"] if row else 0

    async def create_adoption(self, parent_id: int, child_id: int):
        await self.conn.execute(
            "INSERT OR REPLACE INTO adoptions (child_id, parent_id, adopted_at) "
            "VALUES (?, ?, ?)",
            (child_id, parent_id, int(time.time())),
        )
        await self.conn.commit()

    async def remove_adoption(self, parent_id: int, child_id: int):
        await self.conn.execute(
            "DELETE FROM adoptions WHERE parent_id = ? AND child_id = ?",
            (parent_id, child_id),
        )
        await self.conn.commit()

    # ---------- message/voice statistics ----------

    async def bump_message_stat(self, guild_id: int, user_id: int, channel_id: int, day: str):
        await self.conn.execute(
            "INSERT INTO stat_messages (guild_id, user_id, channel_id, day, count) "
            "VALUES (?, ?, ?, ?, 1) "
            "ON CONFLICT(guild_id, user_id, channel_id, day) DO UPDATE SET count = count + 1",
            (guild_id, user_id, channel_id, day),
        )
        await self.conn.commit()

    async def add_voice_seconds(self, guild_id: int, user_id: int, channel_id: int, day: str, seconds: int):
        if seconds <= 0:
            return
        await self.conn.execute(
            "INSERT INTO stat_voice (guild_id, user_id, channel_id, day, seconds) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id, channel_id, day) DO UPDATE SET seconds = seconds + excluded.seconds",
            (guild_id, user_id, channel_id, day, seconds),
        )
        await self.conn.commit()

    async def user_message_total(self, guild_id: int, user_id: int, since_day: str) -> int:
        cur = await self.conn.execute(
            "SELECT COALESCE(SUM(count), 0) AS c FROM stat_messages "
            "WHERE guild_id = ? AND user_id = ? AND day >= ?",
            (guild_id, user_id, since_day),
        )
        row = await cur.fetchone()
        return row["c"]

    async def user_voice_total(self, guild_id: int, user_id: int, since_day: str) -> int:
        cur = await self.conn.execute(
            "SELECT COALESCE(SUM(seconds), 0) AS s FROM stat_voice "
            "WHERE guild_id = ? AND user_id = ? AND day >= ?",
            (guild_id, user_id, since_day),
        )
        row = await cur.fetchone()
        return row["s"]

    async def server_message_total(self, guild_id: int, since_day: str) -> int:
        cur = await self.conn.execute(
            "SELECT COALESCE(SUM(count), 0) AS c FROM stat_messages WHERE guild_id = ? AND day >= ?",
            (guild_id, since_day),
        )
        row = await cur.fetchone()
        return row["c"]

    async def server_voice_total(self, guild_id: int, since_day: str) -> int:
        cur = await self.conn.execute(
            "SELECT COALESCE(SUM(seconds), 0) AS s FROM stat_voice WHERE guild_id = ? AND day >= ?",
            (guild_id, since_day),
        )
        row = await cur.fetchone()
        return row["s"]

    async def rank_message_user(self, guild_id: int, user_id: int, since_day: str):
        """Returns (rank, total) for this user's message count among everyone
        in the guild over the window, or (None, 0) if they have none."""
        cur = await self.conn.execute(
            "SELECT user_id, SUM(count) AS c FROM stat_messages "
            "WHERE guild_id = ? AND day >= ? GROUP BY user_id ORDER BY c DESC",
            (guild_id, since_day),
        )
        for i, row in enumerate(await cur.fetchall(), start=1):
            if row["user_id"] == user_id:
                return i, row["c"]
        return None, 0

    async def rank_voice_user(self, guild_id: int, user_id: int, since_day: str):
        cur = await self.conn.execute(
            "SELECT user_id, SUM(seconds) AS s FROM stat_voice "
            "WHERE guild_id = ? AND day >= ? GROUP BY user_id ORDER BY s DESC",
            (guild_id, since_day),
        )
        for i, row in enumerate(await cur.fetchall(), start=1):
            if row["user_id"] == user_id:
                return i, row["s"]
        return None, 0

    async def top_message_members(self, guild_id: int, since_day: str, limit: int = 3) -> list:
        cur = await self.conn.execute(
            "SELECT user_id, SUM(count) AS total FROM stat_messages "
            "WHERE guild_id = ? AND day >= ? GROUP BY user_id ORDER BY total DESC LIMIT ?",
            (guild_id, since_day, limit),
        )
        return await cur.fetchall()

    async def top_voice_members(self, guild_id: int, since_day: str, limit: int = 3) -> list:
        cur = await self.conn.execute(
            "SELECT user_id, SUM(seconds) AS total FROM stat_voice "
            "WHERE guild_id = ? AND day >= ? GROUP BY user_id ORDER BY total DESC LIMIT ?",
            (guild_id, since_day, limit),
        )
        return await cur.fetchall()

    async def top_message_channels(self, guild_id: int, since_day: str, limit: int = 3) -> list:
        cur = await self.conn.execute(
            "SELECT channel_id, SUM(count) AS total FROM stat_messages "
            "WHERE guild_id = ? AND day >= ? GROUP BY channel_id ORDER BY total DESC LIMIT ?",
            (guild_id, since_day, limit),
        )
        return await cur.fetchall()

    async def top_voice_channels(self, guild_id: int, since_day: str, limit: int = 3) -> list:
        cur = await self.conn.execute(
            "SELECT channel_id, SUM(seconds) AS total FROM stat_voice "
            "WHERE guild_id = ? AND day >= ? GROUP BY channel_id ORDER BY total DESC LIMIT ?",
            (guild_id, since_day, limit),
        )
        return await cur.fetchall()

    async def user_top_channel(self, guild_id: int, user_id: int, since_day: str, voice: bool = False):
        table, col = ("stat_voice", "seconds") if voice else ("stat_messages", "count")
        cur = await self.conn.execute(
            f"SELECT channel_id, SUM({col}) AS total FROM {table} "
            f"WHERE guild_id = ? AND user_id = ? AND day >= ? "
            f"GROUP BY channel_id ORDER BY total DESC LIMIT 1",
            (guild_id, user_id, since_day),
        )
        return await cur.fetchone()

    async def user_daily_series(self, guild_id: int, user_id: int, since_day: str):
        """Returns ({day: message_count}, {day: voice_seconds}) for charting."""
        cur = await self.conn.execute(
            "SELECT day, SUM(count) AS c FROM stat_messages "
            "WHERE guild_id = ? AND user_id = ? AND day >= ? GROUP BY day",
            (guild_id, user_id, since_day),
        )
        msgs = {row["day"]: row["c"] for row in await cur.fetchall()}
        cur = await self.conn.execute(
            "SELECT day, SUM(seconds) AS s FROM stat_voice "
            "WHERE guild_id = ? AND user_id = ? AND day >= ? GROUP BY day",
            (guild_id, user_id, since_day),
        )
        voice = {row["day"]: row["s"] for row in await cur.fetchall()}
        return msgs, voice

    # ============================================================
    # LOGGING
    # ============================================================

    async def set_log_channel(
        self,
        guild_id,
        category,
        channel_id,
    ):
        await self.conn.execute(
            "INSERT OR REPLACE INTO log_config "
            "(guild_id, category, channel_id) "
            "VALUES (?, ?, ?)",
            (
                guild_id,
                category,
                channel_id,
            ),
        )
        await self.conn.commit()

    async def remove_log_channel(self, guild_id, category):
        await self.conn.execute(
            "DELETE FROM log_config "
            "WHERE guild_id = ? AND category = ?",
            (guild_id, category),
        )
        await self.conn.commit()

    async def get_log_channel(self, guild_id, category):
        cur = await self.conn.execute(
            "SELECT channel_id FROM log_config "
            "WHERE guild_id = ? AND category = ?",
            (guild_id, category),
        )

        row = await cur.fetchone()

        return row["channel_id"] if row else None

    async def list_log_channels(self, guild_id):
        cur = await self.conn.execute(
            "SELECT * FROM log_config "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    async def log_ignore_add(self, guild_id, channel_id):
        await self.conn.execute(
            "INSERT OR IGNORE INTO log_ignored "
            "(guild_id, channel_id) VALUES (?, ?)",
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def log_ignore_remove(self, guild_id, channel_id):
        await self.conn.execute(
            "DELETE FROM log_ignored "
            "WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def log_ignore_list(self, guild_id):
        cur = await self.conn.execute(
            "SELECT channel_id FROM log_ignored "
            "WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()

        return [row["channel_id"] for row in rows]

    async def is_log_ignored(self, guild_id, channel_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM log_ignored "
            "WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )
        return (await cur.fetchone()) is not None

    # ============================================================
    # FAKE PERMISSIONS
    # ============================================================

    async def add_fake_permission(
        self,
        guild_id,
        role_id,
        permission,
    ):
        await self.conn.execute(
            "INSERT OR IGNORE INTO fake_permissions "
            "(guild_id, role_id, permission) "
            "VALUES (?, ?, ?)",
            (
                guild_id,
                role_id,
                permission.lower(),
            ),
        )
        await self.conn.commit()

    async def remove_fake_permission(
        self,
        guild_id,
        role_id,
        permission,
    ):
        await self.conn.execute(
            "DELETE FROM fake_permissions "
            "WHERE guild_id = ? "
            "AND role_id = ? "
            "AND permission = ?",
            (
                guild_id,
                role_id,
                permission.lower(),
            ),
        )
        await self.conn.commit()

    async def list_fake_permissions(
        self,
        guild_id,
        role_id=None,
    ):
        if role_id:
            cur = await self.conn.execute(
                "SELECT * FROM fake_permissions "
                "WHERE guild_id = ? AND role_id = ?",
                (
                    guild_id,
                    role_id,
                ),
            )
        else:
            cur = await self.conn.execute(
                "SELECT * FROM fake_permissions "
                "WHERE guild_id = ?",
                (guild_id,),
            )

        return await cur.fetchall()

    async def has_fake_permission(
        self,
        guild_id,
        role_ids,
        permission,
    ):
        if not role_ids:
            return False

        placeholders = ",".join("?" for _ in role_ids)

        cur = await self.conn.execute(
            f"SELECT 1 FROM fake_permissions "
            f"WHERE guild_id = ? "
            f"AND permission = ? "
            f"AND role_id IN ({placeholders})",
            (
                guild_id,
                permission.lower(),
                *role_ids,
            ),
        )

        return (await cur.fetchone()) is not None

    async def reset_fake_permissions(self, guild_id):
        await self.conn.execute(
            "DELETE FROM fake_permissions WHERE guild_id = ?",
            (guild_id,),
        )
        await self.conn.commit()

    # ============================================================
    # WELCOME / GOODBYE / BOOST MESSAGES
    # ============================================================

    async def add_event_message(
        self,
        table,
        guild_id,
        channel_id,
        message,
    ):
        allowed_tables = {
            "welcome_messages",
            "goodbye_messages",
            "boost_messages",
        }

        if table not in allowed_tables:
            raise ValueError(f"Invalid event message table: {table}")

        await self.conn.execute(
            f"INSERT INTO {table} "
            "(guild_id, channel_id, message) "
            "VALUES (?, ?, ?)",
            (
                guild_id,
                channel_id,
                message,
            ),
        )
        await self.conn.commit()

        cur = await self.conn.execute(
            "SELECT last_insert_rowid() AS id"
        )
        row = await cur.fetchone()

        return row["id"]

    async def remove_event_message(
        self,
        table,
        message_row_id,
    ):
        allowed_tables = {
            "welcome_messages",
            "goodbye_messages",
            "boost_messages",
        }

        if table not in allowed_tables:
            raise ValueError(f"Invalid event message table: {table}")

        await self.conn.execute(
            f"DELETE FROM {table} WHERE id = ?",
            (message_row_id,),
        )
        await self.conn.commit()

    async def get_event_message(
        self,
        table,
        message_row_id,
    ):
        allowed_tables = {
            "welcome_messages",
            "goodbye_messages",
            "boost_messages",
        }

        if table not in allowed_tables:
            raise ValueError(f"Invalid event message table: {table}")

        cur = await self.conn.execute(
            f"SELECT * FROM {table} WHERE id = ?",
            (message_row_id,),
        )
        return await cur.fetchone()

    async def list_event_messages(
        self,
        table,
        guild_id,
    ):
        allowed_tables = {
            "welcome_messages",
            "goodbye_messages",
            "boost_messages",
        }

        if table not in allowed_tables:
            raise ValueError(f"Invalid event message table: {table}")

        cur = await self.conn.execute(
            f"SELECT * FROM {table} WHERE guild_id = ?",
            (guild_id,),
        )
        return await cur.fetchall()

    # ============================================================
    # BLACKLIST
    # ============================================================

    async def blacklist_add(
        self,
        user_id,
        reason,
        added_at,
    ):
        await self.conn.execute(
            "INSERT OR REPLACE INTO blacklist "
            "(user_id, reason, added_at) "
            "VALUES (?, ?, ?)",
            (
                user_id,
                reason,
                added_at,
            ),
        )
        await self.conn.commit()

    async def blacklist_remove(self, user_id):
        await self.conn.execute(
            "DELETE FROM blacklist WHERE user_id = ?",
            (user_id,),
        )
        await self.conn.commit()

    async def blacklist_check(self, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM blacklist WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()

    async def blacklist_list(self):
        cur = await self.conn.execute(
            "SELECT * FROM blacklist"
        )
        return await cur.fetchall()

    # ============================================================
    # PERMITTED USERS
    # ============================================================

    async def permit_add(self, user_id, added_at):
        await self.conn.execute(
            "INSERT OR REPLACE INTO permitted_users "
            "(user_id, added_at) VALUES (?, ?)",
            (
                user_id,
                added_at,
            ),
        )
        await self.conn.commit()

    async def permit_remove(self, user_id):
        await self.conn.execute(
            "DELETE FROM permitted_users WHERE user_id = ?",
            (user_id,),
        )
        await self.conn.commit()

    async def permit_check(self, user_id):
        cur = await self.conn.execute(
            "SELECT 1 FROM permitted_users WHERE user_id = ?",
            (user_id,),
        )
        return (await cur.fetchone()) is not None

    async def permit_list(self):
        cur = await self.conn.execute(
            "SELECT * FROM permitted_users"
        )
        return await cur.fetchall()

    # ============================================================
    # BOT CO-OWNERS
    # ============================================================

    async def coowner_add(
        self,
        user_id: int,
        added_at: int,
    ):
        await self.conn.execute(
            "INSERT OR REPLACE INTO bot_coowners "
            "(user_id, added_at) VALUES (?, ?)",
            (
                user_id,
                added_at,
            ),
        )
        await self.conn.commit()

    async def coowner_remove(self, user_id: int):
        await self.conn.execute(
            "DELETE FROM bot_coowners WHERE user_id = ?",
            (user_id,),
        )
        await self.conn.commit()

    async def coowner_check(self, user_id: int) -> bool:
        cur = await self.conn.execute(
            "SELECT 1 FROM bot_coowners WHERE user_id = ?",
            (user_id,),
        )
        return (await cur.fetchone()) is not None

    async def coowner_list(self):
        cur = await self.conn.execute(
            "SELECT * FROM bot_coowners "
            "ORDER BY added_at ASC"
        )
        return await cur.fetchall()

    # ============================================================
    # GLOBAL FILTER WORDS
    # ============================================================

    async def add_global_filter_word(self, word):
        await self.conn.execute(
            "INSERT OR IGNORE INTO global_filter_words "
            "(word) VALUES (?)",
            (word.lower(),),
        )
        await self.conn.commit()

    async def remove_global_filter_word(self, word):
        await self.conn.execute(
            "DELETE FROM global_filter_words "
            "WHERE word = ?",
            (word.lower(),),
        )
        await self.conn.commit()

    async def get_global_filter_words(self):
        cur = await self.conn.execute(
            "SELECT word FROM global_filter_words"
        )
        rows = await cur.fetchall()

        return [row["word"] for row in rows]

    # ============================================================
    # MOD ACTION STATS
    # ============================================================

    async def log_mod_action(
        self,
        guild_id,
        moderator_id,
        action,
        created_at,
    ):
        await self.conn.execute(
            "INSERT INTO mod_actions "
            "(guild_id, moderator_id, action, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                guild_id,
                moderator_id,
                action,
                created_at,
            ),
        )
        await self.conn.commit()

    async def get_mod_action_counts(
        self,
        guild_id,
        moderator_id,
    ):
        cur = await self.conn.execute(
            "SELECT action, COUNT(*) AS count "
            "FROM mod_actions "
            "WHERE guild_id = ? "
            "AND moderator_id = ? "
            "GROUP BY action",
            (
                guild_id,
                moderator_id,
            ),
        )

        rows = await cur.fetchall()

        return {
            row["action"]: row["count"]
            for row in rows
        }

    # ============================================================
    # SCHEDULED NUKES
    # ============================================================

    async def add_nuke_schedule(
        self,
        guild_id,
        channel_id,
        interval_minutes,
        message,
        next_run,
    ):
        await self.conn.execute(
            "INSERT OR REPLACE INTO nuke_schedule "
            "(guild_id, channel_id, interval_minutes, "
            "message, next_run) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                guild_id,
                channel_id,
                interval_minutes,
                message,
                next_run,
            ),
        )
        await self.conn.commit()

    async def remove_nuke_schedule(self, channel_id):
        await self.conn.execute(
            "DELETE FROM nuke_schedule "
            "WHERE channel_id = ?",
            (channel_id,),
        )
        await self.conn.commit()

    async def get_nuke_schedule(self, channel_id):
        cur = await self.conn.execute(
            "SELECT * FROM nuke_schedule "
            "WHERE channel_id = ?",
            (channel_id,),
        )
        return await cur.fetchone()

    async def get_due_nuke_schedules(self, now):
        cur = await self.conn.execute(
            "SELECT * FROM nuke_schedule "
            "WHERE next_run <= ?",
            (now,),
        )
        return await cur.fetchall()

    async def update_nuke_schedule_next_run(
        self,
        channel_id,
        next_run,
    ):
        await self.conn.execute(
            "UPDATE nuke_schedule "
            "SET next_run = ? "
            "WHERE channel_id = ?",
            (
                next_run,
                channel_id,
            ),
        )
        await self.conn.commit()

    # ============================================================
    # INVITE TRACKER
    # ============================================================

    async def record_invite_join(self, guild_id, user_id, inviter_id, code):
        await self.conn.execute(
            "INSERT OR REPLACE INTO invite_joins (guild_id, user_id, inviter_id, invite_code, joined_at, left_at) "
            "VALUES (?, ?, ?, ?, ?, NULL)",
            (guild_id, user_id, inviter_id, code, time.time()),
        )
        await self.conn.commit()

    async def record_invite_leave(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT inviter_id FROM invite_joins WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        row = await cur.fetchone()
        await self.conn.execute(
            "UPDATE invite_joins SET left_at = ? WHERE guild_id = ? AND user_id = ?",
            (time.time(), guild_id, user_id),
        )
        if row and row["inviter_id"]:
            await self.conn.execute(
                "INSERT INTO invite_counts (guild_id, inviter_id, leaves) VALUES (?, ?, 1) "
                "ON CONFLICT(guild_id, inviter_id) DO UPDATE SET leaves = leaves + 1",
                (guild_id, row["inviter_id"]),
            )
        await self.conn.commit()

    async def add_invite_credit(self, guild_id, inviter_id, kind="regular", amount=1):
        col = {"regular": "regular", "fake": "fake", "bonus": "bonus"}[kind]
        await self.conn.execute(
            f"INSERT INTO invite_counts (guild_id, inviter_id, {col}) VALUES (?, ?, ?) "
            f"ON CONFLICT(guild_id, inviter_id) DO UPDATE SET {col} = {col} + excluded.{col}",
            (guild_id, inviter_id, amount),
        )
        await self.conn.commit()

    async def set_bonus_invites(self, guild_id, inviter_id, amount):
        await self.conn.execute(
            "INSERT INTO invite_counts (guild_id, inviter_id, bonus) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, inviter_id) DO UPDATE SET bonus = ?",
            (guild_id, inviter_id, amount, amount),
        )
        await self.conn.commit()

    async def get_invite_counts(self, guild_id, inviter_id):
        cur = await self.conn.execute(
            "SELECT * FROM invite_counts WHERE guild_id = ? AND inviter_id = ?", (guild_id, inviter_id)
        )
        row = await cur.fetchone()
        return row or {"regular": 0, "leaves": 0, "fake": 0, "bonus": 0}

    async def get_invite_leaderboard(self, guild_id, limit=10):
        cur = await self.conn.execute(
            "SELECT inviter_id, regular, leaves, fake, bonus, "
            "(regular - leaves - fake + bonus) AS total FROM invite_counts "
            "WHERE guild_id = ? ORDER BY total DESC LIMIT ?",
            (guild_id, limit),
        )
        return await cur.fetchall()

    async def get_inviter_of(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT inviter_id, invite_code, joined_at FROM invite_joins WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return await cur.fetchone()

    async def get_invited_by(self, guild_id, inviter_id):
        cur = await self.conn.execute(
            "SELECT user_id FROM invite_joins WHERE guild_id = ? AND inviter_id = ? AND left_at IS NULL",
            (guild_id, inviter_id),
        )
        return [r["user_id"] for r in await cur.fetchall()]

    # ============================================================
    # REMINDERS
    # ============================================================

    async def add_reminder(self, user_id, channel_id, guild_id, remind_at, text):
        cur = await self.conn.execute(
            "INSERT INTO reminders (user_id, channel_id, guild_id, remind_at, text, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, channel_id, guild_id, remind_at, text, time.time()),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def list_reminders(self, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM reminders WHERE user_id = ? AND done = 0 ORDER BY remind_at", (user_id,)
        )
        return await cur.fetchall()

    async def cancel_reminder(self, user_id, reminder_id):
        cur = await self.conn.execute(
            "UPDATE reminders SET done = 1 WHERE id = ? AND user_id = ? AND done = 0", (reminder_id, user_id)
        )
        await self.conn.commit()
        return cur.rowcount

    async def due_reminders(self, now):
        cur = await self.conn.execute("SELECT * FROM reminders WHERE done = 0 AND remind_at <= ?", (now,))
        rows = await cur.fetchall()
        if rows:
            ids = [r["id"] for r in rows]
            await self.conn.execute(
                f"UPDATE reminders SET done = 1 WHERE id IN ({','.join('?' * len(ids))})", ids
            )
            await self.conn.commit()
        return rows

    # ============================================================
    # POLLS
    # ============================================================

    async def add_poll(self, guild_id, channel_id, message_id, question, options_json, creator_id, ends_at=None):
        cur = await self.conn.execute(
            "INSERT INTO polls (guild_id, channel_id, message_id, question, options, creator_id, ends_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, message_id, question, options_json, creator_id, ends_at),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def due_polls(self, now):
        cur = await self.conn.execute("SELECT * FROM polls WHERE closed = 0 AND ends_at IS NOT NULL AND ends_at <= ?", (now,))
        return await cur.fetchall()

    async def close_poll(self, poll_id):
        await self.conn.execute("UPDATE polls SET closed = 1 WHERE id = ?", (poll_id,))
        await self.conn.commit()

    async def get_poll_by_message(self, message_id):
        cur = await self.conn.execute("SELECT * FROM polls WHERE message_id = ?", (message_id,))
        return await cur.fetchone()

    # ============================================================
    # SUGGESTIONS
    # ============================================================

    async def get_suggestion_config(self, guild_id):
        cur = await self.conn.execute("SELECT * FROM suggestion_config WHERE guild_id = ?", (guild_id,))
        return await cur.fetchone()

    async def set_suggestion_channel(self, guild_id, channel_id):
        await self.conn.execute(
            "INSERT INTO suggestion_config (guild_id, channel_id) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET channel_id = ?",
            (guild_id, channel_id, channel_id),
        )
        await self.conn.commit()

    async def add_suggestion(self, guild_id, user_id, content, message_id=None):
        cur = await self.conn.execute("SELECT next_id FROM suggestion_config WHERE guild_id = ?", (guild_id,))
        row = await cur.fetchone()
        local_id = (row["next_id"] if row else 1)
        await self.conn.execute(
            "INSERT OR REPLACE INTO suggestion_config (guild_id, channel_id, next_id) VALUES "
            "(?, COALESCE((SELECT channel_id FROM suggestion_config WHERE guild_id = ?), NULL), ?)",
            (guild_id, guild_id, local_id + 1),
        )
        await self.conn.execute(
            "INSERT INTO suggestions (guild_id, local_id, user_id, message_id, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, local_id, user_id, message_id, content, time.time()),
        )
        await self.conn.commit()
        return local_id

    async def set_suggestion_message(self, guild_id, local_id, message_id):
        await self.conn.execute(
            "UPDATE suggestions SET message_id = ? WHERE guild_id = ? AND local_id = ?",
            (message_id, guild_id, local_id),
        )
        await self.conn.commit()

    async def get_suggestion(self, guild_id, local_id):
        cur = await self.conn.execute(
            "SELECT * FROM suggestions WHERE guild_id = ? AND local_id = ?", (guild_id, local_id)
        )
        return await cur.fetchone()

    async def set_suggestion_status(self, guild_id, local_id, status):
        await self.conn.execute(
            "UPDATE suggestions SET status = ? WHERE guild_id = ? AND local_id = ?", (status, guild_id, local_id)
        )
        await self.conn.commit()

    # ============================================================
    # BIRTHDAYS
    # ============================================================

    async def set_birthday(self, guild_id, user_id, month, day, year=None):
        await self.conn.execute(
            "INSERT INTO birthdays (guild_id, user_id, month, day, year) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET month = ?, day = ?, year = ?",
            (guild_id, user_id, month, day, year, month, day, year),
        )
        await self.conn.commit()

    async def remove_birthday(self, guild_id, user_id):
        cur = await self.conn.execute(
            "DELETE FROM birthdays WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        await self.conn.commit()
        return cur.rowcount

    async def get_birthday(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM birthdays WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        return await cur.fetchone()

    async def get_birthdays_on(self, guild_id, month, day):
        cur = await self.conn.execute(
            "SELECT user_id FROM birthdays WHERE guild_id = ? AND month = ? AND day = ?", (guild_id, month, day)
        )
        return [r["user_id"] for r in await cur.fetchall()]

    async def upcoming_birthdays(self, guild_id, limit=10):
        cur = await self.conn.execute(
            "SELECT * FROM birthdays WHERE guild_id = ? ORDER BY month, day LIMIT ?", (guild_id, limit)
        )
        return await cur.fetchall()

    async def get_birthday_config(self, guild_id):
        cur = await self.conn.execute("SELECT * FROM birthday_config WHERE guild_id = ?", (guild_id,))
        return await cur.fetchone()

    async def set_birthday_config(self, guild_id, **fields):
        await self.conn.execute("INSERT OR IGNORE INTO birthday_config (guild_id) VALUES (?)", (guild_id,))
        if fields:
            cols = ", ".join(f"{k} = ?" for k in fields)
            await self.conn.execute(
                f"UPDATE birthday_config SET {cols} WHERE guild_id = ?", list(fields.values()) + [guild_id]
            )
        await self.conn.commit()

    # ============================================================
    # VERIFICATION CHECKPOINT
    # ============================================================

    async def get_verify_config(self, guild_id):
        cur = await self.conn.execute("SELECT * FROM verify_config WHERE guild_id = ?", (guild_id,))
        return await cur.fetchone()

    async def set_verify_config(self, guild_id, **fields):
        await self.conn.execute("INSERT OR IGNORE INTO verify_config (guild_id) VALUES (?)", (guild_id,))
        if fields:
            cols = ", ".join(f"{k} = ?" for k in fields)
            await self.conn.execute(
                f"UPDATE verify_config SET {cols} WHERE guild_id = ?", list(fields.values()) + [guild_id]
            )
        await self.conn.commit()

    async def delete_verify_config(self, guild_id):
        await self.conn.execute("DELETE FROM verify_config WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()

    async def verify_blacklist_add(self, guild_id, user_id, reason=None):
        await self.conn.execute(
            "INSERT OR REPLACE INTO verify_blacklist (guild_id, user_id, reason) VALUES (?, ?, ?)",
            (guild_id, user_id, reason),
        )
        await self.conn.commit()

    async def verify_blacklist_remove(self, guild_id, user_id):
        cur = await self.conn.execute(
            "DELETE FROM verify_blacklist WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        await self.conn.commit()
        return cur.rowcount

    async def verify_blacklist_get(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT * FROM verify_blacklist WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        return await cur.fetchone()

    async def verify_blacklist_list(self, guild_id):
        cur = await self.conn.execute("SELECT * FROM verify_blacklist WHERE guild_id = ?", (guild_id,))
        return await cur.fetchall()

    # ============================================================
    # SERVER BACKUPS
    # ============================================================

    async def add_backup(self, guild_id, name, data: bytes, auto=False):
        cur = await self.conn.execute(
            "INSERT INTO server_backups (guild_id, name, created_at, auto, data) VALUES (?, ?, ?, ?, ?)",
            (guild_id, name, __import__("time").time(), 1 if auto else 0, data),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def list_backups(self, guild_id):
        cur = await self.conn.execute(
            "SELECT id, name, created_at, auto, LENGTH(data) AS size FROM server_backups "
            "WHERE guild_id = ? ORDER BY id DESC",
            (guild_id,),
        )
        return await cur.fetchall()

    async def get_backup(self, backup_id):
        cur = await self.conn.execute("SELECT * FROM server_backups WHERE id = ?", (backup_id,))
        return await cur.fetchone()

    async def delete_backup(self, guild_id, backup_id):
        cur = await self.conn.execute(
            "DELETE FROM server_backups WHERE id = ? AND guild_id = ?", (backup_id, guild_id)
        )
        await self.conn.commit()
        return cur.rowcount

    async def trim_auto_backups(self, guild_id, keep=5):
        await self.conn.execute(
            "DELETE FROM server_backups WHERE guild_id = ? AND auto = 1 AND id NOT IN "
            "(SELECT id FROM server_backups WHERE guild_id = ? AND auto = 1 ORDER BY id DESC LIMIT ?)",
            (guild_id, guild_id, keep),
        )
        await self.conn.commit()

    async def get_backup_settings(self, guild_id):
        cur = await self.conn.execute("SELECT * FROM backup_settings WHERE guild_id = ?", (guild_id,))
        return await cur.fetchone()

    async def set_backup_settings(self, guild_id, **fields):
        await self.conn.execute("INSERT OR IGNORE INTO backup_settings (guild_id) VALUES (?)", (guild_id,))
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE backup_settings SET {cols} WHERE guild_id = ?", list(fields.values()) + [guild_id]
        )
        await self.conn.commit()

    async def list_auto_backup_guilds(self):
        cur = await self.conn.execute("SELECT * FROM backup_settings WHERE auto_hours > 0")
        return await cur.fetchall()

    async def save_pending_restore(self, guild_id, user_id, role_names_json):
        await self.conn.execute(
            "INSERT OR REPLACE INTO pending_role_restores (guild_id, user_id, role_names) VALUES (?, ?, ?)",
            (guild_id, user_id, role_names_json),
        )

    async def commit(self):
        await self.conn.commit()

    async def pop_pending_restore(self, guild_id, user_id):
        cur = await self.conn.execute(
            "SELECT role_names FROM pending_role_restores WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = await cur.fetchone()
        if row:
            await self.conn.execute(
                "DELETE FROM pending_role_restores WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            )
            await self.conn.commit()
        return row["role_names"] if row else None

    async def clear_pending_restores(self, guild_id):
        await self.conn.execute("DELETE FROM pending_role_restores WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()

    # ============================================================
    # OPT-IN MOVE NOTIFICATIONS
    # ============================================================

    async def set_notify_config(self, guild_id, owner_id, name):
        await self.conn.execute(
            "INSERT OR REPLACE INTO notify_config (guild_id, owner_id, name) VALUES (?, ?, ?)",
            (guild_id, owner_id, name),
        )
        await self.conn.commit()

    async def get_notify_config(self, guild_id):
        cur = await self.conn.execute("SELECT * FROM notify_config WHERE guild_id = ?", (guild_id,))
        return await cur.fetchone()

    async def notify_toggle(self, guild_id, user_id):
        """Returns True if the user is now opted in, False if they were removed."""
        cur = await self.conn.execute(
            "SELECT 1 FROM notify_optin WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
        if await cur.fetchone():
            await self.conn.execute(
                "DELETE FROM notify_optin WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
            await self.conn.commit()
            return False
        await self.conn.execute(
            "INSERT OR IGNORE INTO notify_optin (guild_id, user_id) VALUES (?, ?)", (guild_id, user_id))
        await self.conn.commit()
        return True

    async def notify_list(self, guild_id):
        cur = await self.conn.execute("SELECT user_id FROM notify_optin WHERE guild_id = ?", (guild_id,))
        return [r["user_id"] for r in await cur.fetchall()]

    async def notify_remove_everywhere(self, user_id):
        await self.conn.execute("DELETE FROM notify_optin WHERE user_id = ?", (user_id,))
        await self.conn.execute("DELETE FROM notify_pending WHERE user_id = ?", (user_id,))
        await self.conn.commit()

    async def notify_add_pending(self, user_id, guild_id, invite, expires):
        await self.conn.execute(
            "INSERT OR REPLACE INTO notify_pending (user_id, guild_id, invite, expires) VALUES (?, ?, ?, ?)",
            (user_id, guild_id, invite, expires),
        )
        await self.conn.commit()

    async def notify_pop_pending(self, user_id, now):
        cur = await self.conn.execute(
            "SELECT guild_id, invite FROM notify_pending WHERE user_id = ? AND expires > ? ORDER BY expires DESC",
            (user_id, now),
        )
        rows = await cur.fetchall()
        if rows:
            await self.conn.execute("DELETE FROM notify_pending WHERE user_id = ?", (user_id,))
            await self.conn.commit()
        return rows

    # ============================================================
    # FORCED NICKNAMES
    # ============================================================

    async def set_forced_nickname(
        self,
        guild_id,
        user_id,
        nickname,
    ):
        await self.conn.execute(
            "INSERT OR REPLACE INTO forced_nicknames "
            "(guild_id, user_id, nickname) "
            "VALUES (?, ?, ?)",
            (
                guild_id,
                user_id,
                nickname,
            ),
        )
        await self.conn.commit()

    async def remove_forced_nickname(
        self,
        guild_id,
        user_id,
    ):
        await self.conn.execute(
            "DELETE FROM forced_nicknames "
            "WHERE guild_id = ? AND user_id = ?",
            (
                guild_id,
                user_id,
            ),
        )
        await self.conn.commit()

    async def get_forced_nickname(
        self,
        guild_id,
        user_id,
    ):
        cur = await self.conn.execute(
            "SELECT * FROM forced_nicknames "
            "WHERE guild_id = ? AND user_id = ?",
            (
                guild_id,
                user_id,
            ),
        )
        return await cur.fetchone()

    # ============================================================
    # TIMED JAIL
    # ============================================================

    async def get_expired_jails(self, now):
        cur = await self.conn.execute(
            "SELECT * FROM jailed_members "
            "WHERE jail_until IS NOT NULL "
            "AND jail_until <= ?",
            (now,),
        )
        return await cur.fetchall()

    # ============================================================
    # SETTINGS SNAPSHOTS
    # ============================================================

    async def create_settings_snapshot(
        self,
        guild_id: int,
        name: str,
    ):
        """Save persistent guild-scoped bot configuration.

        Runtime/state tables such as warnings, tickets, and active giveaways
        are intentionally excluded.
        """

        tables = (
            "guild_config",
            "autoresponders",
            "reaction_roles",
            "button_roles",
            "ticket_panels",
            "antinuke_config",
            "antiraid_config",
            "filter_config",
            "guild_filter_words",
            "filter_exempt",
            "autoroles",
            "immune",
            "autothreads",
            "level_config",
            "level_roles",
            "tags",
            "staff_roles",
            "command_aliases",
            "starboard_ignored",
            "log_config",
            "log_ignored",
            "fake_permissions",
            "welcome_messages",
            "goodbye_messages",
            "boost_messages",
            "vanity_roles",
            "nuke_schedule",
        )

        snapshot = {}

        for table in tables:
            cur = await self.conn.execute(
                f"SELECT * FROM {table} WHERE guild_id = ?",
                (guild_id,),
            )

            rows = await cur.fetchall()

            snapshot[table] = [
                dict(row)
                for row in rows
            ]

        payload = json.dumps(
            snapshot,
            ensure_ascii=False,
        )

        await self.conn.execute(
            "INSERT INTO settings_snapshots "
            "(guild_id, name, snapshot, created_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id, name) "
            "DO UPDATE SET "
            "snapshot = excluded.snapshot, "
            "created_at = excluded.created_at",
            (
                guild_id,
                name,
                payload,
                int(time.time()),
            ),
        )

        await self.conn.commit()

    async def get_settings_snapshot(
        self,
        guild_id: int,
        name: str,
    ):
        cur = await self.conn.execute(
            "SELECT * FROM settings_snapshots "
            "WHERE guild_id = ? AND name = ?",
            (
                guild_id,
                name,
            ),
        )

        return await cur.fetchone()

    async def load_settings_snapshot(
        self,
        guild_id: int,
        name: str,
    ) -> bool:
        row = await self.get_settings_snapshot(
            guild_id,
            name,
        )

        if row is None:
            return False

        snapshot = json.loads(row["snapshot"])

        tables = tuple(snapshot.keys())

        await self.conn.execute("BEGIN")

        try:
            for table in tables:
                await self.conn.execute(
                    f"DELETE FROM {table} WHERE guild_id = ?",
                    (guild_id,),
                )

                rows = snapshot[table]

                if not rows:
                    continue

                columns = list(rows[0].keys())

                placeholders = ", ".join(
                    "?" for _ in columns
                )

                column_sql = ", ".join(columns)

                for item in rows:
                    await self.conn.execute(
                        f"INSERT INTO {table} "
                        f"({column_sql}) "
                        f"VALUES ({placeholders})",
                        [
                            item.get(column)
                            for column in columns
                        ],
                    )

            await self.conn.commit()

        except Exception:
            await self.conn.rollback()
            raise

        return True

    async def list_settings_snapshots(
        self,
        guild_id: int,
    ):
        cur = await self.conn.execute(
            "SELECT name, created_at "
            "FROM settings_snapshots "
            "WHERE guild_id = ? "
            "ORDER BY name COLLATE NOCASE",
            (guild_id,),
        )

        return await cur.fetchall()


db = Database()
