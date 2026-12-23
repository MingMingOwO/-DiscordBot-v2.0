from pathlib import Path
from typing import Any, Optional

import aiosqlite

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "bot_data.db"

DEFAULT_SETTINGS: dict[str, Any] = {
    "welcome_enabled": 1,
    "welcome_channel_id": None,
    "welcome_msg": "歡迎 {user} 加入 {server}！你是第 **{count}** 位成員！",
    "welcome_color": "#57F287",
    "auto_role_id": None,
    "goodbye_enabled": 1,
    "goodbye_channel_id": None,
    "goodbye_msg": "{name} 離開了 **{server}**，目前伺服器剩下 {count} 位成員。",
    "goodbye_color": "#FEE75C",
    "voice_enabled": 1,
    "voice_hub_id": None,
    "voice_name_template": "🔊 {name} 的語音室",
    "voice_default_limit": 0,
    "ai_enabled": 1,
    "ai_channel_id": None,
    "ai_model": "gemini-3.5-flash-lite",
    "ai_system_prompt": "你是一個友善、聰明且簡潔的 Discord 伺服器助理，請用繁體中文回答。",
    "ai_temperature": 0.7,
    "ai_memory_turns": 8,
    "ai_cooldown_sec": 3,
    "ticket_category_id": None,
    "ticket_staff_role_id": None,
}

ALLOWED_SETTING_COLS = set(DEFAULT_SETTINGS.keys())

GUILD_SETTINGS_MIGRATIONS = {
    "welcome_enabled": "INTEGER DEFAULT 1",
    "welcome_channel_id": "INTEGER",
    "welcome_msg": "TEXT DEFAULT '歡迎 {user} 加入 {server}！你是第 **{count}** 位成員！'",
    "welcome_color": "TEXT DEFAULT '#57F287'",
    "auto_role_id": "INTEGER",
    "goodbye_enabled": "INTEGER DEFAULT 1",
    "goodbye_channel_id": "INTEGER",
    "goodbye_msg": "TEXT DEFAULT '{name} 離開了 **{server}**，目前伺服器剩下 {count} 位成員。'",
    "goodbye_color": "TEXT DEFAULT '#FEE75C'",
    "voice_enabled": "INTEGER DEFAULT 1",
    "voice_hub_id": "INTEGER",
    "voice_name_template": "TEXT DEFAULT '🔊 {name} 的語音室'",
    "voice_default_limit": "INTEGER DEFAULT 0",
    "ai_enabled": "INTEGER DEFAULT 1",
    "ai_channel_id": "INTEGER",
    "ai_model": "TEXT DEFAULT 'gemini-3.5-flash-lite'",
    "ai_system_prompt": "TEXT DEFAULT '你是一個友善、聰明且簡潔的 Discord 伺服器助理，請用繁體中文回答。'",
    "ai_temperature": "REAL DEFAULT 0.7",
    "ai_memory_turns": "INTEGER DEFAULT 8",
    "ai_cooldown_sec": "INTEGER DEFAULT 3",
    "ticket_category_id": "INTEGER",
    "ticket_staff_role_id": "INTEGER",
}


async def get_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH, timeout=30.0)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA busy_timeout=30000;")
    await db.execute("PRAGMA foreign_keys=ON;")
    return db


async def init_db() -> None:
    db = await get_db()
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                welcome_enabled INTEGER DEFAULT 1,
                welcome_channel_id INTEGER,
                welcome_msg TEXT DEFAULT '歡迎 {user} 加入 {server}！你是第 **{count}** 位成員！',
                welcome_color TEXT DEFAULT '#57F287',
                auto_role_id INTEGER,
                goodbye_enabled INTEGER DEFAULT 1,
                goodbye_channel_id INTEGER,
                goodbye_msg TEXT DEFAULT '{name} 離開了 **{server}**，目前伺服器剩下 {count} 位成員。',
                goodbye_color TEXT DEFAULT '#FEE75C',
                voice_enabled INTEGER DEFAULT 1,
                voice_hub_id INTEGER,
                voice_name_template TEXT DEFAULT '🔊 {name} 的語音室',
                voice_default_limit INTEGER DEFAULT 0,
                ai_enabled INTEGER DEFAULT 1,
                ai_channel_id INTEGER,
                ai_model TEXT DEFAULT 'gemini-3.5-flash-lite',
                ai_system_prompt TEXT DEFAULT '你是一個友善、聰明且簡潔的 Discord 伺服器助理，請用繁體中文回答。',
                ai_temperature REAL DEFAULT 0.7,
                ai_memory_turns INTEGER DEFAULT 8,
                ai_cooldown_sec INTEGER DEFAULT 3,
                ticket_category_id INTEGER,
                ticket_staff_role_id INTEGER
            )
        """)

        cursor = await db.execute("PRAGMA table_info(guild_settings)")
        existing_gs_cols = {row[1] for row in await cursor.fetchall()}
        for col, definition in GUILD_SETTINGS_MIGRATIONS.items():
            if col not in existing_gs_cols:
                await db.execute(f"ALTER TABLE guild_settings ADD COLUMN {col} {definition}")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS feedback_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                user_id INTEGER,
                user_name TEXT,
                category TEXT,
                content TEXT,
                status TEXT DEFAULT '待處理',
                admin_note TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
                updated_at TIMESTAMP
            )
        """)

        fb_cursor = await db.execute("PRAGMA table_info(feedback_logs)")
        existing_fb_cols = {row[1] for row in await fb_cursor.fetchall()}
        if "status" not in existing_fb_cols:
            await db.execute("ALTER TABLE feedback_logs ADD COLUMN status TEXT DEFAULT '待處理'")
        if "admin_note" not in existing_fb_cols:
            await db.execute("ALTER TABLE feedback_logs ADD COLUMN admin_note TEXT DEFAULT ''")
        if "updated_at" not in existing_fb_cols:
            await db.execute("ALTER TABLE feedback_logs ADD COLUMN updated_at TIMESTAMP")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS operation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                source TEXT,
                operator TEXT,
                action TEXT,
                details TEXT,
                created_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                channel_id INTEGER UNIQUE,
                opener_id INTEGER,
                opener_name TEXT,
                category TEXT DEFAULT '一般諮詢',
                claimed_by_id INTEGER,
                claimed_by_name TEXT,
                status TEXT DEFAULT '開啟中',
                transcript TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
                closed_at TIMESTAMP,
                closed_by TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS temp_voice_channels (
                channel_id INTEGER PRIMARY KEY,
                guild_id INTEGER,
                owner_id INTEGER,
                owner_name TEXT,
                is_locked INTEGER DEFAULT 0,
                is_hidden INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS ai_chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                channel_id INTEGER,
                user_id INTEGER,
                user_name TEXT,
                role TEXT,
                content TEXT,
                created_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS ai_usage_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                channel_id INTEGER,
                user_id INTEGER,
                model TEXT,
                has_image INTEGER DEFAULT 0,
                latency_ms INTEGER DEFAULT 0,
                success INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_heartbeat (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_seen TIMESTAMP,
                bot_name TEXT,
                guild_count INTEGER DEFAULT 0,
                latency_ms INTEGER DEFAULT 0
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                task_type TEXT,
                payload TEXT,
                operator TEXT,
                status TEXT DEFAULT 'pending',
                result_msg TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
                executed_at TIMESTAMP
            )
        """)

        await db.execute("CREATE INDEX IF NOT EXISTS idx_logs_guild_time ON operation_logs(guild_id, id DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_fb_guild_status ON feedback_logs(guild_id, status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ai_hist_ch ON ai_chat_history(channel_id, id DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_ai_usage_guild_time ON ai_usage_logs(guild_id, created_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_tickets_guild_status ON tickets(guild_id, status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON bot_tasks(status, id ASC)")
        await db.commit()
    finally:
        await db.close()


async def get_guild_settings(guild_id: int) -> dict[str, Any]:
    merged = dict(DEFAULT_SETTINGS)
    merged["guild_id"] = guild_id
    db = await get_db()
    try:
        cursor = await db.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        if row:
            for key in DEFAULT_SETTINGS:
                if key in row.keys() and row[key] is not None:
                    merged[key] = row[key]
    finally:
        await db.close()
    return merged


async def update_guild_settings(guild_id: int, updates: dict[str, Any]) -> None:
    filtered = {k: v for k, v in updates.items() if k in ALLOWED_SETTING_COLS}
    if not filtered:
        return
    cols = list(filtered.keys())
    col_names = ", ".join(["guild_id"] + cols)
    placeholders = ", ".join(["?"] * (len(cols) + 1))
    set_clause = ", ".join([f"{c} = excluded.{c}" for c in cols])
    values = [guild_id] + [filtered[c] for c in cols]

    db = await get_db()
    try:
        await db.execute(
            f"""
            INSERT INTO guild_settings ({col_names}) VALUES ({placeholders})
            ON CONFLICT(guild_id) DO UPDATE SET {set_clause}
            """,
            values,
        )
        await db.commit()
    finally:
        await db.close()


async def log_operation(
    guild_id: Optional[int],
    source: str,
    operator: str,
    action: str,
    details: str,
) -> None:
    if not guild_id:
        return
    db = await get_db()
    try:
        await db.execute(
            """
            INSERT INTO operation_logs (guild_id, source, operator, action, details, created_at)
            VALUES (?, ?, ?, ?, ?, datetime('now', 'localtime'))
            """,
            (guild_id, source, operator, action, details),
        )
        await db.commit()
    finally:
        await db.close()


async def enqueue_task(
    guild_id: int,
    task_type: str,
    payload: str,
    operator: str,
) -> int:
    db = await get_db()
    try:
        cursor = await db.execute(
            """
            INSERT INTO bot_tasks (guild_id, task_type, payload, operator, status, created_at)
            VALUES (?, ?, ?, ?, 'pending', datetime('now', 'localtime'))
            """,
            (guild_id, task_type, payload, operator),
        )
        await db.commit()
        return cursor.lastrowid
    finally:
        await db.close()
