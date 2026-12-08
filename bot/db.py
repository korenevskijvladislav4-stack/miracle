import os
import sqlite3
from datetime import datetime, timedelta, timezone

import aiosqlite

SCHEMA = """
-- Боты розыгрыша. source — код пула (RU / EN / PT / ES / ...).
CREATE TABLE IF NOT EXISTS bots (
    source      TEXT PRIMARY KEY,
    token       TEXT NOT NULL UNIQUE,
    username    TEXT,
    channel_id  TEXT NOT NULL,                     -- пусто для Instagram
    channel_url TEXT NOT NULL,
    language    TEXT NOT NULL DEFAULT 'en',
    platform    TEXT NOT NULL DEFAULT 'telegram',  -- telegram | instagram
    is_active   INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

-- Языки (наборы фраз). Каждый бот работает на одном языке.
CREATE TABLE IF NOT EXISTS languages (
    code     TEXT PRIMARY KEY,
    title    TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0
);

-- Переопределения текстов (то, что отредактировано в админке)
CREATE TABLE IF NOT EXISTS texts (
    language TEXT NOT NULL,
    key      TEXT NOT NULL,
    value    TEXT NOT NULL,
    PRIMARY KEY (language, key)
);

-- Картинки к фразам. Хранятся байтами: file_id у каждого бота свой.
CREATE TABLE IF NOT EXISTS images (
    language TEXT NOT NULL,
    key      TEXT NOT NULL,
    data     BLOB NOT NULL,
    PRIMARY KEY (language, key)
);

-- Все, кто нажал Start в каком-либо боте (воронка)
CREATE TABLE IF NOT EXISTS users (
    telegram_id    INTEGER NOT NULL,
    source_channel TEXT    NOT NULL,
    username       TEXT,
    language       TEXT,
    started_at     TEXT    NOT NULL,
    ref            TEXT,                       -- метка из deep link (?start=...)
    awaiting_code  INTEGER NOT NULL DEFAULT 0, -- подписка подтверждена, ждём код
    PRIMARY KEY (telegram_id, source_channel)
);

-- Участники. PRIMARY KEY по telegram_id гарантирует
-- «1 Telegram ID = 1 участие» сразу для всех ботов.
CREATE TABLE IF NOT EXISTS participants (
    telegram_id             INTEGER PRIMARY KEY,
    username                TEXT,
    full_name               TEXT,
    bot_language            TEXT NOT NULL,
    source_channel          TEXT NOT NULL,
    subscription_status     TEXT NOT NULL DEFAULT 'subscribed',
    participation_status    TEXT NOT NULL DEFAULT 'active',
    registered_at           TEXT NOT NULL,
    subscription_checked_at TEXT,
    code                    TEXT,  -- код с лендинга (на участие не влияет)
    ref                     TEXT   -- источник: метка из deep link
);
CREATE INDEX IF NOT EXISTS idx_participants_source ON participants (source_channel);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def connect(self, default_languages: dict[str, str] | None = None) -> None:
        folder = os.path.dirname(self.path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.executescript(SCHEMA)
        # Колонки, появившиеся после первой версии базы
        for table, column, ddl in (
            ("bots", "language", "TEXT NOT NULL DEFAULT 'en'"),
            ("bots", "platform", "TEXT NOT NULL DEFAULT 'telegram'"),
            ("users", "ref", "TEXT"),
            ("users", "awaiting_code", "INTEGER NOT NULL DEFAULT 0"),
            ("participants", "code", "TEXT"),
            ("participants", "ref", "TEXT"),
        ):
            existing = {row["name"] for row in await self._all(f"PRAGMA table_info({table})")}
            if column not in existing:
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        if default_languages and not await self.list_languages():
            for position, (code, title) in enumerate(default_languages.items()):
                await self.conn.execute(
                    "INSERT INTO languages (code, title, position) VALUES (?, ?, ?)",
                    (code, title, position),
                )
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    async def _all(self, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
        cur = await self.conn.execute(sql, params)
        return await cur.fetchall()

    async def _one(self, sql: str, params: tuple = ()) -> aiosqlite.Row | None:
        cur = await self.conn.execute(sql, params)
        return await cur.fetchone()

    async def _write(self, sql: str, params: tuple = ()) -> None:
        await self.conn.execute(sql, params)
        await self.conn.commit()

    # --- bots ------------------------------------------------------------

    async def list_bots(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM bots ORDER BY created_at")

    async def get_bot(self, source: str) -> aiosqlite.Row | None:
        return await self._one("SELECT * FROM bots WHERE source = ?", (source,))

    async def add_bot(
        self,
        source: str,
        token: str,
        username: str | None,
        channel_id: str,
        channel_url: str,
        language: str,
        platform: str = "telegram",
    ) -> bool:
        """False — бот с таким кодом пула или токеном уже есть."""
        try:
            await self._write(
                "INSERT INTO bots (source, token, username, channel_id, channel_url, "
                "language, platform, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (source, token, username, channel_id, channel_url, language, platform, _now()),
            )
            return True
        except sqlite3.IntegrityError:
            await self.conn.rollback()
            return False

    async def update_bot_channel(
        self, source: str, channel_id: str, channel_url: str, platform: str = "telegram"
    ) -> None:
        await self._write(
            "UPDATE bots SET channel_id = ?, channel_url = ?, platform = ? WHERE source = ?",
            (channel_id, channel_url, platform, source),
        )

    async def set_bot_language(self, source: str, language: str) -> None:
        await self._write("UPDATE bots SET language = ? WHERE source = ?", (language, source))

    async def set_bot_active(self, source: str, active: bool) -> None:
        await self._write("UPDATE bots SET is_active = ? WHERE source = ?", (int(active), source))

    async def delete_bot(self, source: str) -> None:
        await self._write("DELETE FROM bots WHERE source = ?", (source,))

    # --- languages & texts -----------------------------------------------

    async def list_languages(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM languages ORDER BY position, code")

    async def add_language(self, code: str, title: str) -> bool:
        try:
            await self._write(
                "INSERT INTO languages (code, title, position) "
                "VALUES (?, ?, (SELECT COALESCE(MAX(position), 0) + 1 FROM languages))",
                (code, title),
            )
            return True
        except sqlite3.IntegrityError:
            await self.conn.rollback()
            return False

    async def delete_language(self, code: str) -> None:
        await self.conn.execute("DELETE FROM languages WHERE code = ?", (code,))
        await self.conn.execute("DELETE FROM texts WHERE language = ?", (code,))
        await self.conn.execute("DELETE FROM images WHERE language = ?", (code,))
        await self.conn.commit()

    async def list_texts(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM texts")

    async def set_text(self, language: str, key: str, value: str) -> None:
        await self._write(
            "INSERT INTO texts (language, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT (language, key) DO UPDATE SET value = excluded.value",
            (language, key, value),
        )

    async def delete_text(self, language: str, key: str) -> None:
        await self._write("DELETE FROM texts WHERE language = ? AND key = ?", (language, key))

    async def list_images(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM images")

    async def set_image(self, language: str, key: str, data: bytes) -> None:
        await self._write(
            "INSERT INTO images (language, key, data) VALUES (?, ?, ?) "
            "ON CONFLICT (language, key) DO UPDATE SET data = excluded.data",
            (language, key, data),
        )

    async def delete_image(self, language: str, key: str) -> None:
        await self._write("DELETE FROM images WHERE language = ? AND key = ?", (language, key))

    # --- users -----------------------------------------------------------

    async def touch_user(
        self, telegram_id: int, source: str, username: str | None, ref: str | None = None
    ) -> None:
        """Фиксирует вход в бота. Источник (ref) запоминается по первому касанию."""
        await self._write(
            """INSERT INTO users (telegram_id, source_channel, username, started_at, ref)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (telegram_id, source_channel) DO UPDATE SET
                   username = excluded.username,
                   ref = COALESCE(users.ref, excluded.ref)""",
            (telegram_id, source, username, _now(), ref),
        )

    async def get_user(self, telegram_id: int, source: str) -> aiosqlite.Row | None:
        return await self._one(
            "SELECT * FROM users WHERE telegram_id = ? AND source_channel = ?",
            (telegram_id, source),
        )

    async def set_awaiting_code(self, telegram_id: int, source: str) -> None:
        await self._write(
            "UPDATE users SET awaiting_code = 1 WHERE telegram_id = ? AND source_channel = ?",
            (telegram_id, source),
        )

    # --- participants ----------------------------------------------------

    async def get_participant(self, telegram_id: int) -> aiosqlite.Row | None:
        return await self._one("SELECT * FROM participants WHERE telegram_id = ?", (telegram_id,))

    async def register(
        self,
        telegram_id: int,
        username: str | None,
        full_name: str | None,
        language: str,
        source: str,
        code: str | None = None,
        ref: str | None = None,
    ) -> bool:
        """True — участник создан; False — этот Telegram ID уже участвует."""
        try:
            await self._write(
                """INSERT INTO participants
                   (telegram_id, username, full_name, bot_language, source_channel,
                    registered_at, subscription_checked_at, code, ref)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (telegram_id, username, full_name, language, source, _now(), _now(), code, ref),
            )
            return True
        except sqlite3.IntegrityError:
            await self.conn.rollback()
            return False

    async def set_subscription_status(self, telegram_id: int, status: str) -> None:
        await self._write(
            "UPDATE participants SET subscription_status = ?, subscription_checked_at = ? "
            "WHERE telegram_id = ?",
            (status, _now(), telegram_id),
        )

    async def list_participants(self, source: str | None = None) -> list[aiosqlite.Row]:
        if source:
            return await self._all(
                "SELECT * FROM participants WHERE source_channel = ? ORDER BY registered_at",
                (source,),
            )
        return await self._all("SELECT * FROM participants ORDER BY source_channel, registered_at")

    async def list_user_rows(self, telegram_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM users WHERE telegram_id = ? ORDER BY started_at", (telegram_id,)
        )

    async def delete_user(self, telegram_id: int) -> bool:
        """Полный сброс пользователя: участие и следы входа во все боты.

        После этого он проходит сценарий с нуля (подписка -> код) в любом боте.
        """
        cur = await self.conn.execute(
            "DELETE FROM participants WHERE telegram_id = ?", (telegram_id,)
        )
        deleted = cur.rowcount
        cur = await self.conn.execute("DELETE FROM users WHERE telegram_id = ?", (telegram_id,))
        deleted += cur.rowcount
        await self.conn.commit()
        return deleted > 0

    # --- stats -----------------------------------------------------------

    async def ref_stats(self) -> list[aiosqlite.Row]:
        """По каждому пулу и источнику: сколько нажали Start и сколько зарегистрировались."""
        return await self._all(
            """SELECT u.source_channel AS pool, COALESCE(u.ref, '') AS ref,
                      COUNT(*) AS started, COUNT(p.telegram_id) AS joined
               FROM users u
               LEFT JOIN participants p
                      ON p.telegram_id = u.telegram_id AND p.source_channel = u.source_channel
               GROUP BY u.source_channel, COALESCE(u.ref, '')
               ORDER BY u.source_channel, started DESC, ref"""
        )

    async def stats(self) -> dict[str, dict[str, int]]:
        async def grouped(sql: str, params: tuple = ()) -> dict[str, int]:
            return {row[0]: row[1] for row in await self._all(sql, params)}

        day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "started": await grouped(
                "SELECT source_channel, COUNT(*) FROM users GROUP BY source_channel"
            ),
            "participants": await grouped(
                "SELECT source_channel, COUNT(*) FROM participants GROUP BY source_channel"
            ),
            "last_24h": await grouped(
                "SELECT source_channel, COUNT(*) FROM participants "
                "WHERE registered_at >= ? GROUP BY source_channel",
                (day_ago,),
            ),
            "unsubscribed": await grouped(
                "SELECT source_channel, COUNT(*) FROM participants "
                "WHERE subscription_status != 'subscribed' GROUP BY source_channel"
            ),
        }
