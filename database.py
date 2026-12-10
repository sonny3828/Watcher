"""Asynchronous SQLite persistence layer for Watcher."""

from __future__ import annotations

import difflib
import json
import time
from typing import Any

import aiosqlite


def _now_ts() -> int:
    return int(time.time())


class Database:
    """Async SQLite wrapper using aiosqlite in WAL mode."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database has not been initialized. Call await db.init() first.")
        return self._conn

    async def init(self) -> None:
        """Open connection, enable WAL mode, and ensure schema exists."""
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")

        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS gatekeeper_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                message_id INTEGER,
                channel_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                risk_level TEXT NOT NULL,
                risk_reasons TEXT,
                invite_code TEXT,
                inviter_id INTEGER,
                note TEXT,
                reason TEXT,
                handled_by INTEGER,
                dm_status TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_gk_user_status
                ON gatekeeper_requests (user_id, status);
            CREATE INDEX IF NOT EXISTS idx_gk_status
                ON gatekeeper_requests (status);

            CREATE TABLE IF NOT EXISTS member_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                invite_code TEXT,
                inviter_id INTEGER,
                actor_id INTEGER,
                reason TEXT,
                duration TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_history_user
                ON member_history (user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_history_inviter
                ON member_history (inviter_id, user_id);

            CREATE TABLE IF NOT EXISTS temp_bans (
                user_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,
                reason TEXT,
                banned_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_temp_bans_expires
                ON temp_bans (expires_at);

            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                global_name TEXT,
                avatar_hash TEXT,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_user_profiles_avatar
                ON user_profiles (avatar_hash);

            CREATE TABLE IF NOT EXISTS watch_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                list_type TEXT NOT NULL,
                match_type TEXT NOT NULL,
                match_value TEXT NOT NULL,
                action TEXT NOT NULL DEFAULT 'alert',
                reason TEXT,
                added_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                UNIQUE(list_type, match_type, match_value)
            );

            CREATE INDEX IF NOT EXISTS idx_watch_entries_type
                ON watch_entries (list_type, match_type);

            CREATE TABLE IF NOT EXISTS profile_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                field TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_profile_changes_user
                ON profile_changes (user_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS interactive_messages (
                message_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                webhook_id INTEGER,
                mode TEXT NOT NULL DEFAULT 'classic',
                raw_json TEXT NOT NULL,
                components_json TEXT NOT NULL,
                created_by INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_interactive_channel
                ON interactive_messages (channel_id);

            CREATE TABLE IF NOT EXISTS embed_active_threads (
                thread_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                source_message_id INTEGER NOT NULL,
                component_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_embed_threads_lookup
                ON embed_active_threads (source_message_id, component_id, user_id);

            CREATE TABLE IF NOT EXISTS live_embeds (
                message_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                webhook_id INTEGER,
                raw_json TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL DEFAULT 120,
                last_updated_at INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS embed_templates (
                name TEXT PRIMARY KEY,
                json_data TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scheduled_embeds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                json_data TEXT NOT NULL,
                send_at INTEGER NOT NULL,
                created_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_scheduled_embeds_send_at
                ON scheduled_embeds (send_at);
            """
        )
        await self._conn.commit()

    async def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------
    # Gatekeeper requests
    # ------------------------------------------------------------------

    async def create_gatekeeper_request(
        self,
        *,
        guild_id: int,
        user_id: int,
        channel_id: int,
        risk_level: str,
        risk_reasons: list[str],
        invite_code: str | None = None,
        inviter_id: int | None = None,
    ) -> int:
        now = _now_ts()
        cursor = await self.conn.execute(
            """
            INSERT INTO gatekeeper_requests (
                guild_id, user_id, channel_id, status,
                risk_level, risk_reasons, invite_code, inviter_id,
                created_at, updated_at
            )
            VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                user_id,
                channel_id,
                risk_level,
                json.dumps(risk_reasons, ensure_ascii=False),
                invite_code,
                inviter_id,
                now,
                now,
            ),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def set_request_message_id(self, request_id: int, message_id: int) -> None:
        await self.conn.execute(
            "UPDATE gatekeeper_requests SET message_id = ?, updated_at = ? WHERE id = ?",
            (message_id, _now_ts(), request_id),
        )
        await self.conn.commit()

    async def get_request(self, request_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM gatekeeper_requests WHERE id = ?",
            (request_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_pending_request_by_user(self, user_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM gatekeeper_requests
            WHERE user_id = ? AND status = 'pending'
            ORDER BY id DESC LIMIT 1
            """,
            (user_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_latest_request_by_user(self, user_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM gatekeeper_requests
            WHERE user_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (user_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def update_request_status(
        self,
        request_id: int,
        status: str,
        *,
        handled_by: int | None = None,
        reason: str | None = None,
        dm_status: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            UPDATE gatekeeper_requests
            SET status = ?, handled_by = ?, reason = ?, dm_status = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, handled_by, reason, dm_status, _now_ts(), request_id),
        )
        await self.conn.commit()

    async def update_request_note(self, request_id: int, note: str | None) -> None:
        clean_note = note.strip() if note and note.strip() else None
        await self.conn.execute(
            "UPDATE gatekeeper_requests SET note = ?, updated_at = ? WHERE id = ?",
            (clean_note, _now_ts(), request_id),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Member history
    # ------------------------------------------------------------------

    async def add_history_event(
        self,
        user_id: int,
        event_type: str,
        *,
        invite_code: str | None = None,
        inviter_id: int | None = None,
        actor_id: int | None = None,
        reason: str | None = None,
        duration: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO member_history (
                user_id, event_type, invite_code, inviter_id,
                actor_id, reason, duration, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                event_type,
                invite_code,
                inviter_id,
                actor_id,
                reason,
                duration,
                _now_ts(),
            ),
        )
        await self.conn.commit()

    async def get_user_history(self, user_id: int, limit: int = 25) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            """
            SELECT * FROM member_history
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, limit),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Interactive embed messages
    # ------------------------------------------------------------------

    async def upsert_interactive_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        mode: str,
        raw_json: dict[str, Any] | str,
        components_json: dict[str, Any] | str,
        created_by: int | None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        comp_str = (
            components_json
            if isinstance(components_json, str)
            else json.dumps(components_json, ensure_ascii=False)
        )
        await self.conn.execute(
            """
            INSERT INTO interactive_messages (
                message_id, guild_id, channel_id, webhook_id, mode,
                raw_json, components_json, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                mode = excluded.mode,
                raw_json = excluded.raw_json,
                components_json = excluded.components_json,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                mode,
                raw_str,
                comp_str,
                created_by,
                now,
                now,
            ),
        )
        await self.conn.commit()

    async def get_interactive_message(self, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_interactive_message(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Active interactive threads (anti-duplicate)
    # ------------------------------------------------------------------

    async def add_embed_active_thread(
        self,
        *,
        thread_id: int,
        guild_id: int,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO embed_active_threads (
                thread_id, guild_id, source_message_id, component_id, user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                source_message_id = excluded.source_message_id,
                component_id = excluded.component_id,
                user_id = excluded.user_id
            """,
            (thread_id, guild_id, source_message_id, component_id, user_id, _now_ts()),
        )
        await self.conn.commit()

    async def get_embed_active_thread(
        self,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM embed_active_threads
            WHERE source_message_id = ? AND component_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (source_message_id, component_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_embed_active_thread(self, thread_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM embed_active_threads WHERE thread_id = ?",
            (thread_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Live updating embeds
    # ------------------------------------------------------------------

    async def upsert_live_embed(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        raw_json: dict[str, Any] | str,
        interval_seconds: int = 120,
        last_updated_at: int | None = None,
        created_by: int | None = None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        ts_updated = now if last_updated_at is None else last_updated_at
        await self.conn.execute(
            """
            INSERT INTO live_embeds (
                message_id, guild_id, channel_id, webhook_id,
                raw_json, interval_seconds, last_updated_at, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                raw_json = excluded.raw_json,
                interval_seconds = excluded.interval_seconds,
                last_updated_at = excluded.last_updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                raw_str,
                max(30, int(interval_seconds)),
                ts_updated,
                created_by,
                now,
            ),
        )
        await self.conn.commit()

    async def get_all_live_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM live_embeds ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def touch_live_embed(self, message_id: int, updated_at: int | None = None) -> None:
        ts = _now_ts() if updated_at is None else updated_at
        await self.conn.execute(
            "UPDATE live_embeds SET last_updated_at = ? WHERE message_id = ?",
            (ts, message_id),
        )
        await self.conn.commit()

    async def delete_live_embed(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM live_embeds WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Embed templates library
    # ------------------------------------------------------------------

    async def upsert_embed_template(
        self,
        name: str,
        json_data: dict[str, Any] | str,
        created_by: int,
    ) -> str:
        clean_name = name.strip().lower()
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO embed_templates (name, json_data, created_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                json_data = excluded.json_data,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at
            """,
            (clean_name, data_str, created_by, _now_ts()),
        )
        await self.conn.commit()
        return clean_name

    async def get_embed_template(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_embed_templates(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates ORDER BY name ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_embed_template(self, name: str) -> bool:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled embeds
    # ------------------------------------------------------------------

    async def add_scheduled_embed(
        self,
        channel_id: int,
        json_data: dict[str, Any] | str,
        send_at: int,
        created_by: int,
    ) -> int:
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        cursor = await self.conn.execute(
            """
            INSERT INTO scheduled_embeds (channel_id, json_data, send_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, data_str, send_at, created_by, _now_ts()),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def get_due_scheduled_embeds(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds WHERE send_at <= ? ORDER BY send_at ASC, id ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def list_scheduled_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds ORDER BY send_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_scheduled_embed(self, schedule_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM scheduled_embeds WHERE id = ?",
            (schedule_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_user_history_summary(self, user_id: int) -> dict[str, int]:
        cursor = await self.conn.execute(
            """
            SELECT event_type, COUNT(*) AS cnt
            FROM member_history
            WHERE user_id = ?
            GROUP BY event_type
            """,
            (user_id,),
        )
        counts = {"joins": 0, "leaves": 0, "accepted": 0, "kicks": 0, "bans": 0, "unbans": 0}
        mapping = {
            "join": "joins",
            "leave": "leaves",
            "accepted": "accepted",
            "kicked": "kicks",
            "banned": "bans",
            "unbanned": "unbans",
        }
        async for row in cursor:
            key = mapping.get(row["event_type"])
            if key:
                counts[key] = int(row["cnt"])
        return counts

    async def get_inviter_flagged_count(self, inviter_id: int | None) -> int:
        """Count distinct users previously invited by inviter_id who were kicked or banned."""
        if not inviter_id:
            return 0
        cursor = await self.conn.execute(
            """
            SELECT COUNT(DISTINCT j.user_id) AS flagged
            FROM member_history j
            WHERE j.event_type = 'join'
              AND j.inviter_id = ?
              AND EXISTS (
                  SELECT 1 FROM member_history m
                  WHERE m.user_id = j.user_id
                    AND m.event_type IN ('kicked', 'banned')
              )
            """,
            (inviter_id,),
        )
        row = await cursor.fetchone()
        return int(row["flagged"]) if row else 0

    # ------------------------------------------------------------------
    # Temporary bans
    # ------------------------------------------------------------------

    async def add_temp_ban(
        self,
        *,
        user_id: int,
        guild_id: int,
        actor_id: int,
        reason: str | None,
        expires_at: int,
    ) -> None:
        now = _now_ts()
        await self.conn.execute(
            """
            INSERT INTO temp_bans (user_id, guild_id, actor_id, reason, banned_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                actor_id = excluded.actor_id,
                reason = excluded.reason,
                banned_at = excluded.banned_at,
                expires_at = excluded.expires_at
            """,
            (user_id, guild_id, actor_id, reason, now, expires_at),
        )
        await self.conn.commit()

    async def get_expired_temp_bans(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = now_ts if now_ts is not None else _now_ts()
        cursor = await self.conn.execute(
            "SELECT * FROM temp_bans WHERE expires_at <= ? ORDER BY expires_at ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Interactive embed messages
    # ------------------------------------------------------------------

    async def upsert_interactive_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        mode: str,
        raw_json: dict[str, Any] | str,
        components_json: dict[str, Any] | str,
        created_by: int | None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        comp_str = (
            components_json
            if isinstance(components_json, str)
            else json.dumps(components_json, ensure_ascii=False)
        )
        await self.conn.execute(
            """
            INSERT INTO interactive_messages (
                message_id, guild_id, channel_id, webhook_id, mode,
                raw_json, components_json, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                mode = excluded.mode,
                raw_json = excluded.raw_json,
                components_json = excluded.components_json,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                mode,
                raw_str,
                comp_str,
                created_by,
                now,
                now,
            ),
        )
        await self.conn.commit()

    async def get_interactive_message(self, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_interactive_message(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Active interactive threads (anti-duplicate)
    # ------------------------------------------------------------------

    async def add_embed_active_thread(
        self,
        *,
        thread_id: int,
        guild_id: int,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO embed_active_threads (
                thread_id, guild_id, source_message_id, component_id, user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                source_message_id = excluded.source_message_id,
                component_id = excluded.component_id,
                user_id = excluded.user_id
            """,
            (thread_id, guild_id, source_message_id, component_id, user_id, _now_ts()),
        )
        await self.conn.commit()

    async def get_embed_active_thread(
        self,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM embed_active_threads
            WHERE source_message_id = ? AND component_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (source_message_id, component_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_embed_active_thread(self, thread_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM embed_active_threads WHERE thread_id = ?",
            (thread_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Live updating embeds
    # ------------------------------------------------------------------

    async def upsert_live_embed(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        raw_json: dict[str, Any] | str,
        interval_seconds: int = 120,
        last_updated_at: int | None = None,
        created_by: int | None = None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        ts_updated = now if last_updated_at is None else last_updated_at
        await self.conn.execute(
            """
            INSERT INTO live_embeds (
                message_id, guild_id, channel_id, webhook_id,
                raw_json, interval_seconds, last_updated_at, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                raw_json = excluded.raw_json,
                interval_seconds = excluded.interval_seconds,
                last_updated_at = excluded.last_updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                raw_str,
                max(30, int(interval_seconds)),
                ts_updated,
                created_by,
                now,
            ),
        )
        await self.conn.commit()

    async def get_all_live_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM live_embeds ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def touch_live_embed(self, message_id: int, updated_at: int | None = None) -> None:
        ts = _now_ts() if updated_at is None else updated_at
        await self.conn.execute(
            "UPDATE live_embeds SET last_updated_at = ? WHERE message_id = ?",
            (ts, message_id),
        )
        await self.conn.commit()

    async def delete_live_embed(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM live_embeds WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Embed templates library
    # ------------------------------------------------------------------

    async def upsert_embed_template(
        self,
        name: str,
        json_data: dict[str, Any] | str,
        created_by: int,
    ) -> str:
        clean_name = name.strip().lower()
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO embed_templates (name, json_data, created_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                json_data = excluded.json_data,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at
            """,
            (clean_name, data_str, created_by, _now_ts()),
        )
        await self.conn.commit()
        return clean_name

    async def get_embed_template(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_embed_templates(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates ORDER BY name ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_embed_template(self, name: str) -> bool:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled embeds
    # ------------------------------------------------------------------

    async def add_scheduled_embed(
        self,
        channel_id: int,
        json_data: dict[str, Any] | str,
        send_at: int,
        created_by: int,
    ) -> int:
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        cursor = await self.conn.execute(
            """
            INSERT INTO scheduled_embeds (channel_id, json_data, send_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, data_str, send_at, created_by, _now_ts()),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def get_due_scheduled_embeds(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds WHERE send_at <= ? ORDER BY send_at ASC, id ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def list_scheduled_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds ORDER BY send_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_scheduled_embed(self, schedule_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM scheduled_embeds WHERE id = ?",
            (schedule_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_active_temp_bans(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM temp_bans ORDER BY expires_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Interactive embed messages
    # ------------------------------------------------------------------

    async def upsert_interactive_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        mode: str,
        raw_json: dict[str, Any] | str,
        components_json: dict[str, Any] | str,
        created_by: int | None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        comp_str = (
            components_json
            if isinstance(components_json, str)
            else json.dumps(components_json, ensure_ascii=False)
        )
        await self.conn.execute(
            """
            INSERT INTO interactive_messages (
                message_id, guild_id, channel_id, webhook_id, mode,
                raw_json, components_json, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                mode = excluded.mode,
                raw_json = excluded.raw_json,
                components_json = excluded.components_json,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                mode,
                raw_str,
                comp_str,
                created_by,
                now,
                now,
            ),
        )
        await self.conn.commit()

    async def get_interactive_message(self, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_interactive_message(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Active interactive threads (anti-duplicate)
    # ------------------------------------------------------------------

    async def add_embed_active_thread(
        self,
        *,
        thread_id: int,
        guild_id: int,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO embed_active_threads (
                thread_id, guild_id, source_message_id, component_id, user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                source_message_id = excluded.source_message_id,
                component_id = excluded.component_id,
                user_id = excluded.user_id
            """,
            (thread_id, guild_id, source_message_id, component_id, user_id, _now_ts()),
        )
        await self.conn.commit()

    async def get_embed_active_thread(
        self,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM embed_active_threads
            WHERE source_message_id = ? AND component_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (source_message_id, component_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_embed_active_thread(self, thread_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM embed_active_threads WHERE thread_id = ?",
            (thread_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Live updating embeds
    # ------------------------------------------------------------------

    async def upsert_live_embed(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        raw_json: dict[str, Any] | str,
        interval_seconds: int = 120,
        last_updated_at: int | None = None,
        created_by: int | None = None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        ts_updated = now if last_updated_at is None else last_updated_at
        await self.conn.execute(
            """
            INSERT INTO live_embeds (
                message_id, guild_id, channel_id, webhook_id,
                raw_json, interval_seconds, last_updated_at, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                raw_json = excluded.raw_json,
                interval_seconds = excluded.interval_seconds,
                last_updated_at = excluded.last_updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                raw_str,
                max(30, int(interval_seconds)),
                ts_updated,
                created_by,
                now,
            ),
        )
        await self.conn.commit()

    async def get_all_live_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM live_embeds ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def touch_live_embed(self, message_id: int, updated_at: int | None = None) -> None:
        ts = _now_ts() if updated_at is None else updated_at
        await self.conn.execute(
            "UPDATE live_embeds SET last_updated_at = ? WHERE message_id = ?",
            (ts, message_id),
        )
        await self.conn.commit()

    async def delete_live_embed(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM live_embeds WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Embed templates library
    # ------------------------------------------------------------------

    async def upsert_embed_template(
        self,
        name: str,
        json_data: dict[str, Any] | str,
        created_by: int,
    ) -> str:
        clean_name = name.strip().lower()
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO embed_templates (name, json_data, created_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                json_data = excluded.json_data,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at
            """,
            (clean_name, data_str, created_by, _now_ts()),
        )
        await self.conn.commit()
        return clean_name

    async def get_embed_template(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_embed_templates(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates ORDER BY name ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_embed_template(self, name: str) -> bool:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled embeds
    # ------------------------------------------------------------------

    async def add_scheduled_embed(
        self,
        channel_id: int,
        json_data: dict[str, Any] | str,
        send_at: int,
        created_by: int,
    ) -> int:
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        cursor = await self.conn.execute(
            """
            INSERT INTO scheduled_embeds (channel_id, json_data, send_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, data_str, send_at, created_by, _now_ts()),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def get_due_scheduled_embeds(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds WHERE send_at <= ? ORDER BY send_at ASC, id ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def list_scheduled_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds ORDER BY send_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_scheduled_embed(self, schedule_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM scheduled_embeds WHERE id = ?",
            (schedule_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def remove_temp_ban(self, user_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM temp_bans WHERE user_id = ?",
            (user_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # User profiles & internal correlation
    # ------------------------------------------------------------------

    async def upsert_user_profile(
        self,
        user_id: int,
        username: str,
        global_name: str | None = None,
        avatar_hash: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO user_profiles (user_id, username, global_name, avatar_hash, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                global_name = excluded.global_name,
                avatar_hash = COALESCE(excluded.avatar_hash, user_profiles.avatar_hash),
                updated_at = excluded.updated_at
            """,
            (user_id, username, global_name, avatar_hash, _now_ts()),
        )
        await self.conn.commit()

    async def get_user_profile(self, user_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM user_profiles WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def find_users_by_avatar_hash(
        self,
        avatar_hash: str | None,
        exclude_user_id: int,
    ) -> list[dict[str, Any]]:
        if not avatar_hash:
            return []
        cursor = await self.conn.execute(
            """
            SELECT user_id, username, global_name, avatar_hash, updated_at
            FROM user_profiles
            WHERE avatar_hash = ? AND user_id != ?
            ORDER BY updated_at DESC
            LIMIT 10
            """,
            (avatar_hash, exclude_user_id),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Interactive embed messages
    # ------------------------------------------------------------------

    async def upsert_interactive_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        mode: str,
        raw_json: dict[str, Any] | str,
        components_json: dict[str, Any] | str,
        created_by: int | None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        comp_str = (
            components_json
            if isinstance(components_json, str)
            else json.dumps(components_json, ensure_ascii=False)
        )
        await self.conn.execute(
            """
            INSERT INTO interactive_messages (
                message_id, guild_id, channel_id, webhook_id, mode,
                raw_json, components_json, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                mode = excluded.mode,
                raw_json = excluded.raw_json,
                components_json = excluded.components_json,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                mode,
                raw_str,
                comp_str,
                created_by,
                now,
                now,
            ),
        )
        await self.conn.commit()

    async def get_interactive_message(self, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_interactive_message(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Active interactive threads (anti-duplicate)
    # ------------------------------------------------------------------

    async def add_embed_active_thread(
        self,
        *,
        thread_id: int,
        guild_id: int,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO embed_active_threads (
                thread_id, guild_id, source_message_id, component_id, user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                source_message_id = excluded.source_message_id,
                component_id = excluded.component_id,
                user_id = excluded.user_id
            """,
            (thread_id, guild_id, source_message_id, component_id, user_id, _now_ts()),
        )
        await self.conn.commit()

    async def get_embed_active_thread(
        self,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM embed_active_threads
            WHERE source_message_id = ? AND component_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (source_message_id, component_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_embed_active_thread(self, thread_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM embed_active_threads WHERE thread_id = ?",
            (thread_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Live updating embeds
    # ------------------------------------------------------------------

    async def upsert_live_embed(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        raw_json: dict[str, Any] | str,
        interval_seconds: int = 120,
        last_updated_at: int | None = None,
        created_by: int | None = None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        ts_updated = now if last_updated_at is None else last_updated_at
        await self.conn.execute(
            """
            INSERT INTO live_embeds (
                message_id, guild_id, channel_id, webhook_id,
                raw_json, interval_seconds, last_updated_at, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                raw_json = excluded.raw_json,
                interval_seconds = excluded.interval_seconds,
                last_updated_at = excluded.last_updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                raw_str,
                max(30, int(interval_seconds)),
                ts_updated,
                created_by,
                now,
            ),
        )
        await self.conn.commit()

    async def get_all_live_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM live_embeds ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def touch_live_embed(self, message_id: int, updated_at: int | None = None) -> None:
        ts = _now_ts() if updated_at is None else updated_at
        await self.conn.execute(
            "UPDATE live_embeds SET last_updated_at = ? WHERE message_id = ?",
            (ts, message_id),
        )
        await self.conn.commit()

    async def delete_live_embed(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM live_embeds WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Embed templates library
    # ------------------------------------------------------------------

    async def upsert_embed_template(
        self,
        name: str,
        json_data: dict[str, Any] | str,
        created_by: int,
    ) -> str:
        clean_name = name.strip().lower()
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO embed_templates (name, json_data, created_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                json_data = excluded.json_data,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at
            """,
            (clean_name, data_str, created_by, _now_ts()),
        )
        await self.conn.commit()
        return clean_name

    async def get_embed_template(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_embed_templates(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates ORDER BY name ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_embed_template(self, name: str) -> bool:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled embeds
    # ------------------------------------------------------------------

    async def add_scheduled_embed(
        self,
        channel_id: int,
        json_data: dict[str, Any] | str,
        send_at: int,
        created_by: int,
    ) -> int:
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        cursor = await self.conn.execute(
            """
            INSERT INTO scheduled_embeds (channel_id, json_data, send_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, data_str, send_at, created_by, _now_ts()),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def get_due_scheduled_embeds(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds WHERE send_at <= ? ORDER BY send_at ASC, id ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def list_scheduled_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds ORDER BY send_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_scheduled_embed(self, schedule_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM scheduled_embeds WHERE id = ?",
            (schedule_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def find_similar_flagged_users(
        self,
        username: str,
        exclude_user_id: int,
        threshold: float = 0.78,
    ) -> list[dict[str, Any]]:
        target = username.strip().lower()
        if len(target) < 3:
            return []

        cursor = await self.conn.execute(
            """
            SELECT DISTINCT p.user_id, p.username, p.global_name, m.event_type
            FROM user_profiles p
            JOIN member_history m ON m.user_id = p.user_id
            WHERE p.user_id != ?
              AND m.event_type IN ('kicked', 'banned')
            """,
            (exclude_user_id,),
        )
        rows = await cursor.fetchall()

        matches_by_user: dict[int, dict[str, Any]] = {}
        for row in rows:
            cand = (row["username"] or "").strip().lower()
            if not cand:
                continue
            ratio = difflib.SequenceMatcher(None, target, cand).ratio()
            if ratio >= threshold:
                uid = int(row["user_id"])
                existing = matches_by_user.get(uid)
                if existing is None or ratio > existing["similarity"]:
                    matches_by_user[uid] = {
                        "user_id": uid,
                        "username": row["username"],
                        "global_name": row["global_name"],
                        "event_type": row["event_type"],
                        "similarity": round(ratio, 2),
                    }

        ranked = sorted(matches_by_user.values(), key=lambda x: x["similarity"], reverse=True)
        return ranked[:5]

    # ------------------------------------------------------------------
    # Watchlist & Blacklist
    # ------------------------------------------------------------------

    async def add_watch_entry(
        self,
        *,
        list_type: str,
        match_type: str,
        match_value: str,
        action: str,
        reason: str | None,
        added_by: int,
    ) -> int:
        normalized_value = match_value.strip()
        if match_type == "keyword":
            normalized_value = normalized_value.lower()
        now = _now_ts()

        await self.conn.execute(
            """
            INSERT INTO watch_entries (
                list_type, match_type, match_value, action, reason, added_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(list_type, match_type, match_value) DO UPDATE SET
                action = excluded.action,
                reason = excluded.reason,
                added_by = excluded.added_by,
                created_at = excluded.created_at
            """,
            (list_type, match_type, normalized_value, action, reason, added_by, now),
        )
        await self.conn.commit()
        cursor = await self.conn.execute(
            """
            SELECT id FROM watch_entries
            WHERE list_type = ? AND match_type = ? AND match_value = ?
            """,
            (list_type, match_type, normalized_value),
        )
        row = await cursor.fetchone()
        assert row is not None
        return int(row["id"])

    async def remove_watch_entry(self, entry_id: int, list_type: str | None = None) -> bool:
        if list_type is not None:
            cursor = await self.conn.execute(
                "DELETE FROM watch_entries WHERE id = ? AND list_type = ?",
                (entry_id, list_type),
            )
        else:
            cursor = await self.conn.execute(
                "DELETE FROM watch_entries WHERE id = ?",
                (entry_id,),
            )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def list_watch_entries(self, list_type: str) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            """
            SELECT * FROM watch_entries
            WHERE list_type = ?
            ORDER BY id DESC
            """,
            (list_type,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Interactive embed messages
    # ------------------------------------------------------------------

    async def upsert_interactive_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        mode: str,
        raw_json: dict[str, Any] | str,
        components_json: dict[str, Any] | str,
        created_by: int | None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        comp_str = (
            components_json
            if isinstance(components_json, str)
            else json.dumps(components_json, ensure_ascii=False)
        )
        await self.conn.execute(
            """
            INSERT INTO interactive_messages (
                message_id, guild_id, channel_id, webhook_id, mode,
                raw_json, components_json, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                mode = excluded.mode,
                raw_json = excluded.raw_json,
                components_json = excluded.components_json,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                mode,
                raw_str,
                comp_str,
                created_by,
                now,
                now,
            ),
        )
        await self.conn.commit()

    async def get_interactive_message(self, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_interactive_message(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Active interactive threads (anti-duplicate)
    # ------------------------------------------------------------------

    async def add_embed_active_thread(
        self,
        *,
        thread_id: int,
        guild_id: int,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO embed_active_threads (
                thread_id, guild_id, source_message_id, component_id, user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                source_message_id = excluded.source_message_id,
                component_id = excluded.component_id,
                user_id = excluded.user_id
            """,
            (thread_id, guild_id, source_message_id, component_id, user_id, _now_ts()),
        )
        await self.conn.commit()

    async def get_embed_active_thread(
        self,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM embed_active_threads
            WHERE source_message_id = ? AND component_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (source_message_id, component_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_embed_active_thread(self, thread_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM embed_active_threads WHERE thread_id = ?",
            (thread_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Live updating embeds
    # ------------------------------------------------------------------

    async def upsert_live_embed(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        raw_json: dict[str, Any] | str,
        interval_seconds: int = 120,
        last_updated_at: int | None = None,
        created_by: int | None = None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        ts_updated = now if last_updated_at is None else last_updated_at
        await self.conn.execute(
            """
            INSERT INTO live_embeds (
                message_id, guild_id, channel_id, webhook_id,
                raw_json, interval_seconds, last_updated_at, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                raw_json = excluded.raw_json,
                interval_seconds = excluded.interval_seconds,
                last_updated_at = excluded.last_updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                raw_str,
                max(30, int(interval_seconds)),
                ts_updated,
                created_by,
                now,
            ),
        )
        await self.conn.commit()

    async def get_all_live_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM live_embeds ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def touch_live_embed(self, message_id: int, updated_at: int | None = None) -> None:
        ts = _now_ts() if updated_at is None else updated_at
        await self.conn.execute(
            "UPDATE live_embeds SET last_updated_at = ? WHERE message_id = ?",
            (ts, message_id),
        )
        await self.conn.commit()

    async def delete_live_embed(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM live_embeds WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Embed templates library
    # ------------------------------------------------------------------

    async def upsert_embed_template(
        self,
        name: str,
        json_data: dict[str, Any] | str,
        created_by: int,
    ) -> str:
        clean_name = name.strip().lower()
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO embed_templates (name, json_data, created_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                json_data = excluded.json_data,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at
            """,
            (clean_name, data_str, created_by, _now_ts()),
        )
        await self.conn.commit()
        return clean_name

    async def get_embed_template(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_embed_templates(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates ORDER BY name ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_embed_template(self, name: str) -> bool:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled embeds
    # ------------------------------------------------------------------

    async def add_scheduled_embed(
        self,
        channel_id: int,
        json_data: dict[str, Any] | str,
        send_at: int,
        created_by: int,
    ) -> int:
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        cursor = await self.conn.execute(
            """
            INSERT INTO scheduled_embeds (channel_id, json_data, send_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, data_str, send_at, created_by, _now_ts()),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def get_due_scheduled_embeds(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds WHERE send_at <= ? ORDER BY send_at ASC, id ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def list_scheduled_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds ORDER BY send_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_scheduled_embed(self, schedule_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM scheduled_embeds WHERE id = ?",
            (schedule_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def match_watch_entries(
        self,
        *,
        user_id: int,
        username: str,
        global_name: str | None = None,
        nick: str | None = None,
        avatar_hash: str | None = None,
    ) -> list[dict[str, Any]]:
        cursor = await self.conn.execute("SELECT * FROM watch_entries")
        rows = await cursor.fetchall()

        name_candidates = [
            s.strip().lower()
            for s in (username, global_name, nick)
            if s and s.strip()
        ]
        uid_str = str(user_id)
        matches: list[dict[str, Any]] = []

        for row in rows:
            entry = dict(row)
            mtype = entry["match_type"]
            mval = entry["match_value"]
            matched = False
            if mtype == "user_id" and mval == uid_str:
                matched = True
            elif mtype == "avatar_hash" and avatar_hash and mval == avatar_hash:
                matched = True
            elif mtype == "keyword" and mval:
                kw = mval.lower()
                if any(kw in cand for cand in name_candidates):
                    matched = True

            if matched:
                matches.append(entry)

        # Prioritize blacklist entries before watchlist entries
        matches.sort(key=lambda e: (0 if e["list_type"] == "blacklist" else 1, e["id"]))
        return matches

    # ------------------------------------------------------------------
    # Profile changes
    # ------------------------------------------------------------------

    async def add_profile_change(
        self,
        user_id: int,
        field: str,
        old_value: str | None,
        new_value: str | None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO profile_changes (user_id, field, old_value, new_value, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, field, old_value, new_value, _now_ts()),
        )
        await self.conn.commit()

    async def get_profile_changes(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            """
            SELECT * FROM profile_changes
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, limit),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Interactive embed messages
    # ------------------------------------------------------------------

    async def upsert_interactive_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        mode: str,
        raw_json: dict[str, Any] | str,
        components_json: dict[str, Any] | str,
        created_by: int | None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        comp_str = (
            components_json
            if isinstance(components_json, str)
            else json.dumps(components_json, ensure_ascii=False)
        )
        await self.conn.execute(
            """
            INSERT INTO interactive_messages (
                message_id, guild_id, channel_id, webhook_id, mode,
                raw_json, components_json, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                mode = excluded.mode,
                raw_json = excluded.raw_json,
                components_json = excluded.components_json,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                mode,
                raw_str,
                comp_str,
                created_by,
                now,
                now,
            ),
        )
        await self.conn.commit()

    async def get_interactive_message(self, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_interactive_message(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Active interactive threads (anti-duplicate)
    # ------------------------------------------------------------------

    async def add_embed_active_thread(
        self,
        *,
        thread_id: int,
        guild_id: int,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO embed_active_threads (
                thread_id, guild_id, source_message_id, component_id, user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                source_message_id = excluded.source_message_id,
                component_id = excluded.component_id,
                user_id = excluded.user_id
            """,
            (thread_id, guild_id, source_message_id, component_id, user_id, _now_ts()),
        )
        await self.conn.commit()

    async def get_embed_active_thread(
        self,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM embed_active_threads
            WHERE source_message_id = ? AND component_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (source_message_id, component_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_embed_active_thread(self, thread_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM embed_active_threads WHERE thread_id = ?",
            (thread_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Live updating embeds
    # ------------------------------------------------------------------

    async def upsert_live_embed(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        raw_json: dict[str, Any] | str,
        interval_seconds: int = 120,
        last_updated_at: int | None = None,
        created_by: int | None = None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        ts_updated = now if last_updated_at is None else last_updated_at
        await self.conn.execute(
            """
            INSERT INTO live_embeds (
                message_id, guild_id, channel_id, webhook_id,
                raw_json, interval_seconds, last_updated_at, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                raw_json = excluded.raw_json,
                interval_seconds = excluded.interval_seconds,
                last_updated_at = excluded.last_updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                raw_str,
                max(30, int(interval_seconds)),
                ts_updated,
                created_by,
                now,
            ),
        )
        await self.conn.commit()

    async def get_all_live_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM live_embeds ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def touch_live_embed(self, message_id: int, updated_at: int | None = None) -> None:
        ts = _now_ts() if updated_at is None else updated_at
        await self.conn.execute(
            "UPDATE live_embeds SET last_updated_at = ? WHERE message_id = ?",
            (ts, message_id),
        )
        await self.conn.commit()

    async def delete_live_embed(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM live_embeds WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Embed templates library
    # ------------------------------------------------------------------

    async def upsert_embed_template(
        self,
        name: str,
        json_data: dict[str, Any] | str,
        created_by: int,
    ) -> str:
        clean_name = name.strip().lower()
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO embed_templates (name, json_data, created_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                json_data = excluded.json_data,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at
            """,
            (clean_name, data_str, created_by, _now_ts()),
        )
        await self.conn.commit()
        return clean_name

    async def get_embed_template(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_embed_templates(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates ORDER BY name ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_embed_template(self, name: str) -> bool:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled embeds
    # ------------------------------------------------------------------

    async def add_scheduled_embed(
        self,
        channel_id: int,
        json_data: dict[str, Any] | str,
        send_at: int,
        created_by: int,
    ) -> int:
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        cursor = await self.conn.execute(
            """
            INSERT INTO scheduled_embeds (channel_id, json_data, send_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, data_str, send_at, created_by, _now_ts()),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def get_due_scheduled_embeds(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds WHERE send_at <= ? ORDER BY send_at ASC, id ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def list_scheduled_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds ORDER BY send_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_scheduled_embed(self, schedule_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM scheduled_embeds WHERE id = ?",
            (schedule_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Inviter audit
    # ------------------------------------------------------------------

    async def get_inviter_audit(self, inviter_id: int) -> list[dict[str, Any]]:
        """Return all users invited by inviter_id with their latest status and flags."""
        cursor = await self.conn.execute(
            """
            SELECT
                j.user_id,
                MAX(j.created_at) AS last_join_at,
                (
                    SELECT j2.invite_code FROM member_history j2
                    WHERE j2.user_id = j.user_id AND j2.event_type = 'join' AND j2.inviter_id = ?
                    ORDER BY j2.created_at DESC, j2.id DESC LIMIT 1
                ) AS invite_code,
                (
                    SELECT g.status FROM gatekeeper_requests g
                    WHERE g.user_id = j.user_id
                    ORDER BY g.id DESC LIMIT 1
                ) AS latest_status,
                EXISTS(
                    SELECT 1 FROM member_history m
                    WHERE m.user_id = j.user_id AND m.event_type = 'kicked'
                ) AS ever_kicked,
                EXISTS(
                    SELECT 1 FROM member_history m
                    WHERE m.user_id = j.user_id AND m.event_type = 'banned'
                ) AS ever_banned,
                EXISTS(
                    SELECT 1 FROM member_history m
                    WHERE m.user_id = j.user_id AND m.event_type = 'accepted'
                ) AS ever_accepted
            FROM member_history j
            WHERE j.event_type = 'join' AND j.inviter_id = ?
            GROUP BY j.user_id
            ORDER BY last_join_at DESC
            """,
            (inviter_id, inviter_id),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Interactive embed messages
    # ------------------------------------------------------------------

    async def upsert_interactive_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        mode: str,
        raw_json: dict[str, Any] | str,
        components_json: dict[str, Any] | str,
        created_by: int | None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        comp_str = (
            components_json
            if isinstance(components_json, str)
            else json.dumps(components_json, ensure_ascii=False)
        )
        await self.conn.execute(
            """
            INSERT INTO interactive_messages (
                message_id, guild_id, channel_id, webhook_id, mode,
                raw_json, components_json, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                mode = excluded.mode,
                raw_json = excluded.raw_json,
                components_json = excluded.components_json,
                updated_at = excluded.updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                mode,
                raw_str,
                comp_str,
                created_by,
                now,
                now,
            ),
        )
        await self.conn.commit()

    async def get_interactive_message(self, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_interactive_message(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM interactive_messages WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Active interactive threads (anti-duplicate)
    # ------------------------------------------------------------------

    async def add_embed_active_thread(
        self,
        *,
        thread_id: int,
        guild_id: int,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO embed_active_threads (
                thread_id, guild_id, source_message_id, component_id, user_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                source_message_id = excluded.source_message_id,
                component_id = excluded.component_id,
                user_id = excluded.user_id
            """,
            (thread_id, guild_id, source_message_id, component_id, user_id, _now_ts()),
        )
        await self.conn.commit()

    async def get_embed_active_thread(
        self,
        source_message_id: int,
        component_id: str,
        user_id: int,
    ) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            """
            SELECT * FROM embed_active_threads
            WHERE source_message_id = ? AND component_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (source_message_id, component_id, user_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def delete_embed_active_thread(self, thread_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM embed_active_threads WHERE thread_id = ?",
            (thread_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Live updating embeds
    # ------------------------------------------------------------------

    async def upsert_live_embed(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        webhook_id: int | None,
        raw_json: dict[str, Any] | str,
        interval_seconds: int = 120,
        last_updated_at: int | None = None,
        created_by: int | None = None,
    ) -> None:
        now = _now_ts()
        raw_str = raw_json if isinstance(raw_json, str) else json.dumps(raw_json, ensure_ascii=False)
        ts_updated = now if last_updated_at is None else last_updated_at
        await self.conn.execute(
            """
            INSERT INTO live_embeds (
                message_id, guild_id, channel_id, webhook_id,
                raw_json, interval_seconds, last_updated_at, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                channel_id = excluded.channel_id,
                webhook_id = excluded.webhook_id,
                raw_json = excluded.raw_json,
                interval_seconds = excluded.interval_seconds,
                last_updated_at = excluded.last_updated_at
            """,
            (
                message_id,
                guild_id,
                channel_id,
                webhook_id,
                raw_str,
                max(30, int(interval_seconds)),
                ts_updated,
                created_by,
                now,
            ),
        )
        await self.conn.commit()

    async def get_all_live_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM live_embeds ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def touch_live_embed(self, message_id: int, updated_at: int | None = None) -> None:
        ts = _now_ts() if updated_at is None else updated_at
        await self.conn.execute(
            "UPDATE live_embeds SET last_updated_at = ? WHERE message_id = ?",
            (ts, message_id),
        )
        await self.conn.commit()

    async def delete_live_embed(self, message_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM live_embeds WHERE message_id = ?",
            (message_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Embed templates library
    # ------------------------------------------------------------------

    async def upsert_embed_template(
        self,
        name: str,
        json_data: dict[str, Any] | str,
        created_by: int,
    ) -> str:
        clean_name = name.strip().lower()
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        await self.conn.execute(
            """
            INSERT INTO embed_templates (name, json_data, created_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                json_data = excluded.json_data,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at
            """,
            (clean_name, data_str, created_by, _now_ts()),
        )
        await self.conn.commit()
        return clean_name

    async def get_embed_template(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_embed_templates(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM embed_templates ORDER BY name ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_embed_template(self, name: str) -> bool:
        clean_name = name.strip().lower()
        cursor = await self.conn.execute(
            "DELETE FROM embed_templates WHERE name = ?",
            (clean_name,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled embeds
    # ------------------------------------------------------------------

    async def add_scheduled_embed(
        self,
        channel_id: int,
        json_data: dict[str, Any] | str,
        send_at: int,
        created_by: int,
    ) -> int:
        data_str = json_data if isinstance(json_data, str) else json.dumps(json_data, ensure_ascii=False)
        cursor = await self.conn.execute(
            """
            INSERT INTO scheduled_embeds (channel_id, json_data, send_at, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (channel_id, data_str, send_at, created_by, _now_ts()),
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def get_due_scheduled_embeds(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds WHERE send_at <= ? ORDER BY send_at ASC, id ASC",
            (ts,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def list_scheduled_embeds(self) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM scheduled_embeds ORDER BY send_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def delete_scheduled_embed(self, schedule_id: int) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM scheduled_embeds WHERE id = ?",
            (schedule_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0
