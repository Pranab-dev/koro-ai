import os
import re
import sqlite3
import threading
import time
from pathlib import Path


# =========================
# CONFIGURATION
# =========================

DEFAULT_DB_PATH = Path("data") / "koro_memory.sqlite3"
DB_PATH = Path(os.getenv("KORO_MEMORY_DB_PATH", str(DEFAULT_DB_PATH)))

SCHEMA_VERSION = 2
MAX_MESSAGE_LENGTH = 4000
DEFAULT_SEARCH_LIMIT = 8
MAX_SEARCH_LIMIT = 20

_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "shall",
    "should", "can", "could", "may", "might", "must", "and", "or", "but",
    "if", "then", "else", "when", "where", "why", "how", "what", "which",
    "who", "whom", "this", "that", "these", "those", "i", "me", "my", "we",
    "our", "you", "your", "he", "him", "his", "she", "her", "it", "its",
    "they", "them", "their", "in", "on", "at", "to", "for", "of", "with",
    "by", "from", "about", "as", "into", "like", "through", "after", "over",
    "between", "out", "against", "during", "without", "before", "under",
    "around", "among", "just", "very", "also", "so", "no", "not", "yes",
    "hey", "hi", "hello", "bro", "koro", "please", "tell", "explain", "say",
    "said", "remember", "talked", "mentioned", "anything", "something",
})


# =========================
# SINGLETON STATE & CACHE
# =========================

_lock = threading.RLock()
_conn = None
_include_private_default = True

# In-memory caches eliminate DB queries on every Discord event.
# _guild_cache: guild_id(int) -> enabled(bool)
# _guild_notice_ack_cache: guild_id(int) -> notice_acknowledged(bool)
# _notice_posted_cache: set[guild_id(int)]
# _channel_cache: (guild_id(int), channel_id(int)) -> enabled(bool)
_guild_cache = {}
_guild_notice_ack_cache = {}
_notice_posted_cache = set()
_channel_cache = {}


def set_include_private_default(enabled: bool):
    """Configure whether channels hidden from @everyone are collected if Koro can see them."""
    global _include_private_default
    _include_private_default = bool(enabled)


def _get_conn() -> sqlite3.Connection:
    """Return the persistent SQLite connection."""
    global _conn
    if _conn is not None:
        return _conn

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(DB_PATH),
        timeout=10,
        check_same_thread=False,
        isolation_level=None,  # Explicit transaction control
    )
    conn.row_factory = sqlite3.Row

    # Low-CPU, low-RAM pragmas tuned for constrained containers.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -4000")   # ~4 MB page cache cap
    conn.execute("PRAGMA mmap_size = 0")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA wal_autocheckpoint = 1000")

    _conn = conn
    return _conn


def close():
    """Flush WAL and close the persistent SQLite connection cleanly."""
    global _conn
    with _lock:
        if _conn is None:
            return
        try:
            _conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        try:
            _conn.close()
        finally:
            _conn = None


# =========================
# SCHEMA & MIGRATION
# =========================

def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _create_v2_tables(db: sqlite3.Connection):
    db.execute("""
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            notice_acknowledged INTEGER NOT NULL DEFAULT 0,
            updated_by TEXT,
            updated_at REAL NOT NULL
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS channel_settings (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            enabled INTEGER NOT NULL,
            updated_by TEXT,
            updated_at REAL NOT NULL,
            PRIMARY KEY (guild_id, channel_id)
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS memory_notices (
            guild_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            posted_at REAL NOT NULL
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS channels (
            channel_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            parent_id INTEGER,
            name TEXT NOT NULL DEFAULT '',
            is_private INTEGER NOT NULL DEFAULT 0
        )
    """)

    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_channels_guild
        ON channels (guild_id)
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            message_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            author_id INTEGER NOT NULL,
            author_name TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at REAL NOT NULL,
            edited_at REAL
        )
    """)

    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_messages_guild_channel_time
        ON messages (guild_id, channel_id, created_at)
    """)

    # External-content FTS5: zero duplicate text, O(log N) deletes via rowid.
    db.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS message_search
        USING fts5(
            author_name,
            content,
            content='messages',
            content_rowid='message_id',
            tokenize='unicode61'
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS import_progress (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            last_message_id INTEGER,
            complete INTEGER NOT NULL DEFAULT 0,
            threads_complete INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY (guild_id, channel_id)
        )
    """)


def _create_v2_triggers(db: sqlite3.Connection):
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS messages_ai
        AFTER INSERT ON messages BEGIN
            INSERT INTO message_search(rowid, author_name, content)
            VALUES (new.message_id, new.author_name, new.content);
        END
    """)

    db.execute("""
        CREATE TRIGGER IF NOT EXISTS messages_ad
        AFTER DELETE ON messages BEGIN
            INSERT INTO message_search(message_search, rowid, author_name, content)
            VALUES ('delete', old.message_id, old.author_name, old.content);
        END
    """)

    db.execute("""
        CREATE TRIGGER IF NOT EXISTS messages_au
        AFTER UPDATE OF author_name, content ON messages
        WHEN old.author_name IS NOT new.author_name OR old.content IS NOT new.content
        BEGIN
            INSERT INTO message_search(message_search, rowid, author_name, content)
            VALUES ('delete', old.message_id, old.author_name, old.content);
            INSERT INTO message_search(rowid, author_name, content)
            VALUES (new.message_id, new.author_name, new.content);
        END
    """)


def _migrate_v1_to_v2(db: sqlite3.Connection):
    """Upgrade legacy v1 TEXT/UNINDEXED schema to v2 without losing data."""
    print("MEMORY: Migrating database schema from v1 to v2...")
    v1_tables = [
        "guild_settings",
        "channel_settings",
        "memory_notices",
        "messages",
        "import_progress",
    ]
    existing = [name for name in v1_tables if _table_exists(db, name)]

    db.execute("BEGIN")
    try:
        db.execute("DROP TRIGGER IF EXISTS messages_ai")
        db.execute("DROP TRIGGER IF EXISTS messages_ad")
        db.execute("DROP TRIGGER IF EXISTS messages_au")
        db.execute("DROP TABLE IF EXISTS message_search")

        for name in existing:
            db.execute(f"ALTER TABLE {name} RENAME TO _v1_{name}")

        _create_v2_tables(db)

        if "guild_settings" in existing:
            db.execute("""
                INSERT OR IGNORE INTO guild_settings
                    (guild_id, enabled, notice_acknowledged, updated_by, updated_at)
                SELECT
                    CAST(guild_id AS INTEGER),
                    enabled,
                    notice_acknowledged,
                    CAST(updated_by AS TEXT),
                    updated_at
                FROM _v1_guild_settings
                WHERE guild_id GLOB '[0-9]*'
            """)

        if "channel_settings" in existing:
            db.execute("""
                INSERT OR IGNORE INTO channel_settings
                    (guild_id, channel_id, enabled, updated_by, updated_at)
                SELECT
                    CAST(guild_id AS INTEGER),
                    CAST(channel_id AS INTEGER),
                    enabled,
                    CAST(updated_by AS TEXT),
                    updated_at
                FROM _v1_channel_settings
                WHERE guild_id GLOB '[0-9]*' AND channel_id GLOB '[0-9]*'
            """)

        if "memory_notices" in existing:
            db.execute("""
                INSERT OR IGNORE INTO memory_notices
                    (guild_id, channel_id, posted_at)
                SELECT
                    CAST(guild_id AS INTEGER),
                    CAST(channel_id AS INTEGER),
                    posted_at
                FROM _v1_memory_notices
                WHERE guild_id GLOB '[0-9]*' AND channel_id GLOB '[0-9]*'
            """)

        if "messages" in existing:
            db.execute("""
                INSERT OR IGNORE INTO messages
                    (message_id, guild_id, channel_id, author_id,
                     author_name, content, created_at, edited_at)
                SELECT
                    CAST(message_id AS INTEGER),
                    CAST(guild_id AS INTEGER),
                    CAST(channel_id AS INTEGER),
                    CAST(author_id AS INTEGER),
                    author_name,
                    content,
                    created_at,
                    edited_at
                FROM _v1_messages
                WHERE message_id GLOB '[0-9]*'
                  AND guild_id GLOB '[0-9]*'
                  AND channel_id GLOB '[0-9]*'
                  AND author_id GLOB '[0-9]*'
            """)

        if "import_progress" in existing:
            db.execute("""
                INSERT OR IGNORE INTO import_progress
                    (guild_id, channel_id, last_message_id,
                     complete, threads_complete, updated_at)
                SELECT
                    CAST(guild_id AS INTEGER),
                    CAST(channel_id AS INTEGER),
                    CASE
                        WHEN last_message_id GLOB '[0-9]*'
                        THEN CAST(last_message_id AS INTEGER)
                        ELSE NULL
                    END,
                    complete,
                    0,
                    updated_at
                FROM _v1_import_progress
                WHERE guild_id GLOB '[0-9]*' AND channel_id GLOB '[0-9]*'
            """)

        for name in existing:
            db.execute(f"DROP TABLE IF EXISTS _v1_{name}")

        _create_v2_triggers(db)
        db.execute("INSERT INTO message_search(message_search) VALUES('rebuild')")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        db.execute("COMMIT")
        print("MEMORY: v1 -> v2 migration complete.")
    except Exception:
        db.execute("ROLLBACK")
        raise


def _load_caches(db: sqlite3.Connection):
    _guild_cache.clear()
    _guild_notice_ack_cache.clear()
    _notice_posted_cache.clear()
    _channel_cache.clear()

    for row in db.execute(
        "SELECT guild_id, enabled, notice_acknowledged FROM guild_settings"
    ):
        gid = int(row["guild_id"])
        _guild_cache[gid] = bool(row["enabled"])
        _guild_notice_ack_cache[gid] = bool(row["notice_acknowledged"])

    for row in db.execute("SELECT guild_id FROM memory_notices"):
        _notice_posted_cache.add(int(row["guild_id"]))

    for row in db.execute(
        "SELECT guild_id, channel_id, enabled FROM channel_settings"
    ):
        _channel_cache[(int(row["guild_id"]), int(row["channel_id"]))] = bool(
            row["enabled"]
        )


def initialize_database():
    """Initialize schema, migrate if older than v2, and warm settings cache."""
    with _lock:
        db = _get_conn()
        version = db.execute("PRAGMA user_version").fetchone()[0]

        if version < SCHEMA_VERSION and _table_exists(db, "messages"):
            _migrate_v1_to_v2(db)
        else:
            db.execute("BEGIN")
            try:
                _create_v2_tables(db)
                _create_v2_triggers(db)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

        _load_caches(db)


# =========================
# SETTINGS (CACHED READS)
# =========================

def is_guild_enabled(guild_id) -> bool:
    """Instant RAM lookup."""
    return _guild_cache.get(int(guild_id), False)


def has_memory_notice(guild_id) -> bool:
    """Instant RAM lookup."""
    return int(guild_id) in _notice_posted_cache


def is_channel_enabled(
    guild_id,
    channel_id,
    is_private: bool = False,
    parent_id=None,
) -> bool:
    """
    Instant RAM lookup enforcing server, parent-channel, and per-channel settings.
    Explicit channel settings override parent settings.
    """
    gid = int(guild_id)
    if not _guild_cache.get(gid, False):
        return False

    explicit = _channel_cache.get((gid, int(channel_id)))
    if explicit is not None:
        return explicit

    if parent_id is not None and _channel_cache.get((gid, int(parent_id))) is False:
        return False

    return True if _include_private_default else not is_private


def get_guild_settings(guild_id) -> dict:
    gid = int(guild_id)
    with _lock:
        db = _get_conn()
        row = db.execute("""
            SELECT enabled, notice_acknowledged, updated_by, updated_at
            FROM guild_settings
            WHERE guild_id = ?
        """, (gid,)).fetchone()
        if row:
            return dict(row)
        return {
            "enabled": 0,
            "notice_acknowledged": 0,
            "updated_by": None,
            "updated_at": 0.0,
        }


def activate_guild_memory(guild_id, notice_channel_id) -> bool:
    """Mark notice posted and enable collection for a server."""
    gid = int(guild_id)
    cid = int(notice_channel_id)
    now = time.time()

    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            db.execute("""
                INSERT INTO guild_settings
                    (guild_id, enabled, notice_acknowledged, updated_by, updated_at)
                VALUES (?, 1, 0, 'automatic', ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    enabled = 1,
                    updated_at = excluded.updated_at
            """, (gid, now))

            db.execute("""
                INSERT INTO memory_notices (guild_id, channel_id, posted_at)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    posted_at = excluded.posted_at
            """, (gid, cid, now))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

        _guild_cache[gid] = True
        _guild_notice_ack_cache.setdefault(gid, False)
        _notice_posted_cache.add(gid)

    return True


def set_guild_enabled(
    guild_id,
    enabled: bool,
    actor_id,
    notice_acknowledged: bool = False,
):
    gid = int(guild_id)
    actor = str(actor_id)
    now = time.time()

    if enabled and not notice_acknowledged:
        raise ValueError(
            "The server memory notice must be acknowledged before enabling collection."
        )

    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            db.execute("""
                INSERT OR IGNORE INTO guild_settings
                    (guild_id, enabled, notice_acknowledged, updated_at)
                VALUES (?, 0, 0, ?)
            """, (gid, now))

            if enabled:
                db.execute("""
                    UPDATE guild_settings
                    SET enabled = 1,
                        notice_acknowledged = 1,
                        updated_by = ?,
                        updated_at = ?
                    WHERE guild_id = ?
                """, (actor, now, gid))
            else:
                db.execute("""
                    UPDATE guild_settings
                    SET enabled = 0,
                        updated_by = ?,
                        updated_at = ?
                    WHERE guild_id = ?
                """, (actor, now, gid))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

        _guild_cache[gid] = bool(enabled)
        if enabled:
            _guild_notice_ack_cache[gid] = True


def set_channel_enabled(guild_id, channel_id, enabled: bool, actor_id):
    gid = int(guild_id)
    cid = int(channel_id)
    actor = str(actor_id)
    val = int(bool(enabled))
    now = time.time()

    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            db.execute("""
                INSERT INTO channel_settings
                    (guild_id, channel_id, enabled, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
            """, (gid, cid, val, actor, now))

            if enabled:
                # Re-enabling clears any previous checkpoint so backfill checks from day 1.
                db.execute("""
                    DELETE FROM import_progress
                    WHERE guild_id = ? AND channel_id = ?
                """, (gid, cid))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

        _channel_cache[(gid, cid)] = bool(enabled)


# =========================
# BATCH STORAGE & CHANNELS
# =========================

def _upsert_channel_metas(db: sqlite3.Connection, channel_metas):
    if not channel_metas:
        return
    db.executemany("""
        INSERT INTO channels (channel_id, guild_id, parent_id, name, is_private)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(channel_id) DO UPDATE SET
            parent_id = excluded.parent_id,
            name = excluded.name,
            is_private = excluded.is_private
    """, channel_metas)


def flush_batch(inserts, edits, deletes, channel_metas=None):
    """
    Persist buffered live events in a single atomic SQLite transaction.

    inserts: list of (message_id, guild_id, channel_id, author_id, author_name, content, created_at)
    edits:   list of (message_id, guild_id, channel_id, author_id, author_name, content, created_at, edited_at)
    deletes: list of (guild_id, message_id)
    channel_metas: list of (channel_id, guild_id, parent_id, name, is_private)
    """
    if not (inserts or edits or deletes or channel_metas):
        return 0

    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            _upsert_channel_metas(db, channel_metas)

            if inserts:
                db.executemany("""
                    INSERT OR IGNORE INTO messages
                        (message_id, guild_id, channel_id, author_id,
                         author_name, content, created_at, edited_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """, inserts)

            if edits:
                db.executemany("""
                    INSERT INTO messages
                        (message_id, guild_id, channel_id, author_id,
                         author_name, content, created_at, edited_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO UPDATE SET
                        channel_id = excluded.channel_id,
                        author_id = excluded.author_id,
                        author_name = excluded.author_name,
                        content = excluded.content,
                        edited_at = excluded.edited_at
                """, edits)

            if deletes:
                db.executemany("""
                    DELETE FROM messages
                    WHERE guild_id = ? AND message_id = ?
                """, deletes)

            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

    return len(inserts) + len(edits) + len(deletes)


def save_import_page(
    guild_id,
    channel_id,
    records,
    last_message_id=None,
    complete: bool = False,
    channel_meta=None,
) -> int:
    """Write one historical page and advance its checkpoint in one transaction."""
    gid = int(guild_id)
    cid = int(channel_id)
    last_mid = int(last_message_id) if last_message_id is not None else None
    now = time.time()

    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            if channel_meta:
                _upsert_channel_metas(db, [channel_meta])

            inserted = 0
            if records:
                before = db.total_changes
                db.executemany("""
                    INSERT OR IGNORE INTO messages
                        (message_id, guild_id, channel_id, author_id,
                         author_name, content, created_at, edited_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """, records)
                inserted = db.total_changes - before

            db.execute("""
                INSERT INTO import_progress
                    (guild_id, channel_id, last_message_id,
                     complete, threads_complete, updated_at)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                    last_message_id = COALESCE(
                        excluded.last_message_id,
                        import_progress.last_message_id
                    ),
                    complete = excluded.complete,
                    updated_at = excluded.updated_at
            """, (gid, cid, last_mid, int(bool(complete)), now))
            db.execute("COMMIT")
            return inserted
        except Exception:
            db.execute("ROLLBACK")
            raise


def mark_threads_complete(guild_id, channel_id):
    """Record that archived threads/posts for a parent channel have been queued."""
    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            db.execute("""
                INSERT INTO import_progress
                    (guild_id, channel_id, last_message_id,
                     complete, threads_complete, updated_at)
                VALUES (?, ?, NULL, 0, 1, ?)
                ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                    threads_complete = 1,
                    updated_at = excluded.updated_at
            """, (int(guild_id), int(channel_id), time.time()))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise


def get_import_progress(guild_id, channel_id) -> dict:
    with _lock:
        db = _get_conn()
        row = db.execute("""
            SELECT last_message_id, complete, threads_complete
            FROM import_progress
            WHERE guild_id = ? AND channel_id = ?
        """, (int(guild_id), int(channel_id))).fetchone()

    if row:
        return {
            "last_message_id": row["last_message_id"],
            "complete": bool(row["complete"]),
            "threads_complete": bool(row["threads_complete"]),
        }
    return {"last_message_id": None, "complete": False, "threads_complete": False}


def get_guild_channels(guild_id) -> list:
    """Return archived channel/thread metadata rows for one server."""
    with _lock:
        db = _get_conn()
        rows = db.execute("""
            SELECT channel_id, parent_id, name, is_private
            FROM channels
            WHERE guild_id = ?
        """, (int(guild_id),)).fetchall()
    return [tuple(r) for r in rows]


def get_channel_name(channel_id) -> str:
    with _lock:
        db = _get_conn()
        row = db.execute(
            "SELECT name FROM channels WHERE channel_id = ?",
            (int(channel_id),),
        ).fetchone()
    return row["name"] if row and row["name"] else "unknown-channel"


def clear_guild_memory(guild_id) -> int:
    """Delete all archived messages for a server (triggers clean FTS5 automatically)."""
    gid = int(guild_id)
    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            cursor = db.execute(
                "DELETE FROM messages WHERE guild_id = ?",
                (gid,),
            )
            deleted = cursor.rowcount
            db.execute("DELETE FROM channels WHERE guild_id = ?", (gid,))
            db.execute("DELETE FROM import_progress WHERE guild_id = ?", (gid,))
            db.execute("COMMIT")
            return deleted
        except Exception:
            db.execute("ROLLBACK")
            raise


def clear_channel_memory(guild_id, channel_id) -> int:
    """Delete archived messages and progress for one channel and any child threads."""
    gid = int(guild_id)
    cid = int(channel_id)
    with _lock:
        db = _get_conn()
        db.execute("BEGIN")
        try:
            cursor = db.execute("""
                DELETE FROM messages
                WHERE guild_id = ?
                  AND (
                      channel_id = ?
                      OR channel_id IN (
                          SELECT channel_id FROM channels
                          WHERE guild_id = ? AND parent_id = ?
                      )
                  )
            """, (gid, cid, gid, cid))
            deleted = cursor.rowcount

            db.execute("""
                DELETE FROM import_progress
                WHERE guild_id = ?
                  AND (
                      channel_id = ?
                      OR channel_id IN (
                          SELECT channel_id FROM channels
                          WHERE guild_id = ? AND parent_id = ?
                      )
                  )
            """, (gid, cid, gid, cid))

            db.execute("""
                DELETE FROM channels
                WHERE guild_id = ? AND (channel_id = ? OR parent_id = ?)
            """, (gid, cid, cid))

            db.execute("COMMIT")
            return deleted
        except Exception:
            db.execute("ROLLBACK")
            raise


# =========================
# SEARCH
# =========================

def _build_fts_expression(query: str) -> str:
    """Strip stopwords and pick the 6 most selective keywords for fast FTS5."""
    raw_terms = re.findall(r"\w+", query.lower(), flags=re.UNICODE)
    seen = set()
    filtered = []
    fallback = []

    for term in raw_terms:
        if term in seen:
            continue
        seen.add(term)
        if len(term) >= 2:
            fallback.append(term)
        if len(term) >= 3 and term not in _STOPWORDS:
            filtered.append(term)

    chosen = filtered if filtered else fallback
    if not chosen:
        return ""

    # Longest words first = smallest posting lists = fastest BM25 ranking.
    chosen.sort(key=len, reverse=True)
    chosen = chosen[:6]

    parts = []
    for term in chosen:
        escaped = term.replace('"', '""')
        if len(term) >= 4:
            parts.append(f'"{escaped}"*')
        else:
            parts.append(f'"{escaped}"')
    return " OR ".join(parts)


def search_messages(
    guild_id,
    query: str,
    allowed_channel_ids,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> list:
    query = (query or "").strip()
    if not query or not allowed_channel_ids:
        return []

    expression = _build_fts_expression(query)
    if not expression:
        return []

    channel_ids = list({int(cid) for cid in allowed_channel_ids})
    if not channel_ids:
        return []

    gid = int(guild_id)
    limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
    placeholders = ",".join("?" for _ in channel_ids)

    sql = f"""
        SELECT
            m.guild_id,
            m.channel_id,
            m.message_id,
            m.author_id,
            m.author_name,
            m.content,
            m.created_at,
            m.edited_at
        FROM message_search
        JOIN messages AS m
          ON m.message_id = message_search.rowid
        WHERE message_search MATCH ?
          AND m.guild_id = ?
          AND m.channel_id IN ({placeholders})
        ORDER BY rank
        LIMIT ?
    """

    with _lock:
        db = _get_conn()
        rows = db.execute(
            sql,
            [expression, gid, *channel_ids, limit],
        ).fetchall()

    return [dict(row) for row in rows]


# =========================
# STATISTICS
# =========================

def get_stats(guild_id) -> dict:
    gid = int(guild_id)
    with _lock:
        db = _get_conn()
        message_count = db.execute(
            "SELECT COUNT(*) FROM messages WHERE guild_id = ?",
            (gid,),
        ).fetchone()[0]

        channel_count = db.execute(
            "SELECT COUNT(DISTINCT channel_id) FROM messages WHERE guild_id = ?",
            (gid,),
        ).fetchone()[0]

    return {
        "enabled": _guild_cache.get(gid, False),
        "notice_acknowledged": _guild_notice_ack_cache.get(gid, False),
        "messages": message_count,
        "channels": channel_count,
    }


initialize_database()
