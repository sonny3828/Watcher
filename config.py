"""Configuration loading and validation from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    """Raised when required environment configuration is missing or invalid."""


def _require_str(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Variable d'environnement manquante ou vide : {name}")
    return value


def _require_int(name: str) -> int:
    raw = _require_str(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"La variable {name} doit être un entier valide (reçu: {raw!r})") from exc


def _optional_int(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"La variable {name} doit être un entier valide (reçu: {raw!r})") from exc


def _optional_int_set(name: str) -> frozenset[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return frozenset()
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            ids.add(int(cleaned))
        except ValueError as exc:
            raise ConfigError(
                f"La variable {name} doit contenir uniquement des entiers séparés par des virgules (reçu: {cleaned!r})"
            ) from exc
    return frozenset(ids)


def _optional_str_set(name: str) -> frozenset[str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True, slots=True)
class Config:
    """Validated bot configuration."""

    discord_token: str
    guild_id: int
    gatekeeper_channel_id: int
    logs_channel_id: int
    member_role_id: int
    admin_role_id: int | None
    admin_user_ids: frozenset[int]
    database_path: str
    allowed_monitored_services: frozenset[str]

    @classmethod
    def from_env(cls) -> Config:
        """Load configuration from .env / environment variables."""
        load_dotenv()
        return cls(
            discord_token=_require_str("DISCORD_TOKEN"),
            guild_id=_require_int("GUILD_ID"),
            gatekeeper_channel_id=_require_int("GATEKEEPER_CHANNEL_ID"),
            logs_channel_id=_require_int("LOGS_CHANNEL_ID"),
            member_role_id=_require_int("MEMBER_ROLE_ID"),
            admin_role_id=_optional_int("ADMIN_ROLE_ID"),
            admin_user_ids=_optional_int_set("ADMIN_USER_IDS"),
            database_path=os.getenv("DATABASE_PATH", "watcher.db").strip() or "watcher.db",
            allowed_monitored_services=_optional_str_set("ALLOWED_MONITORED_SERVICES"),
        )
