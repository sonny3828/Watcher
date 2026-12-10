"""JSON validation, live dynamic variables, and Discord Classic / Components V2 rendering engine."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import discord

try:
    import psutil
except ImportError:  # pragma: no cover - optional at import time before pip install
    psutil = None  # type: ignore[assignment]

logger = logging.getLogger("watcher.embed_engine")

# ----------------------------------------------------------------------
# Discord API limits
# ----------------------------------------------------------------------

MAX_CONTENT_LEN = 2000
MAX_EMBEDS = 10
MAX_EMBED_TITLE = 256
MAX_EMBED_DESC = 4096
MAX_EMBED_FIELDS = 25
MAX_FIELD_NAME = 256
MAX_FIELD_VALUE = 1024
MAX_FOOTER_TEXT = 2048
MAX_AUTHOR_NAME = 256
MAX_EMBED_TOTAL = 6000
MAX_ACTION_ROWS = 5

MAX_POLL_QUESTION = 300
MAX_POLL_ANSWERS = 10
MAX_POLL_ANSWER_TEXT = 55
MIN_POLL_HOURS = 1
MAX_POLL_HOURS = 768

MAX_V2_COMPONENTS = 40
MAX_V2_TEXT_TOTAL = 4000
MAX_V2_GALLERY_ITEMS = 10
MAX_V2_SECTION_TEXTS = 3

MAX_BUTTON_LABEL = 80
MAX_SELECT_PLACEHOLDER = 150
MAX_SELECT_OPTIONS = 25
MAX_MODAL_TITLE = 45
MAX_MODAL_FIELDS = 5
MAX_MODAL_LABEL = 45

VALID_BUTTON_STYLES = frozenset({"link", "primary", "secondary", "success", "danger"})
VALID_BUTTON_ACTIONS = frozenset({"link", "toggle_role", "ephemeral_embed", "modal", "create_thread"})
VALID_TEXT_SELECT_ACTIONS = frozenset({"role_select", "info_select"})
VALID_NATIVE_SELECT_TYPES = frozenset(
    {"user_select", "channel_select", "role_select_native", "mentionable_select"}
)
VALID_NATIVE_SELECT_ACTIONS = frozenset({"log_selection", "ephemeral_ack"})
VALID_CHANNEL_TYPES = frozenset(
    {
        "text",
        "voice",
        "category",
        "news",
        "announcement",
        "stage",
        "forum",
        "media",
        "public_thread",
        "private_thread",
    }
)

_HEX_COLOR_RE = re.compile(r"^(?:#|0x)?([0-9a-fA-F]{6})$")
_SERVICE_VAR_RE = re.compile(r"\{\{service_status:([a-zA-Z0-9_.@-]+)\}\}")
_CUSTOM_EMOJI_RE = re.compile(r"^<(a?):([a-zA-Z0-9_]{1,32}):(\d{15,22})>$")
_LIVE_TOKEN_RE = re.compile(
    r"\{\{(?:service_status:[a-zA-Z0-9_.@-]+|last_sync|member_count|boost_count|vps_cpu|vps_ram)\}\}"
)


class EmbedValidationError(ValueError):
    """Raised when an embed JSON file fails syntax or Discord schema validation."""

    def __init__(self, errors: list[str] | str) -> None:
        if isinstance(errors, str):
            self.errors = [errors]
        else:
            self.errors = errors
        super().__init__("\n".join(self.errors))

    def format_discord(self, max_items: int = 12) -> str:
        lines = [f"• {err}" for err in self.errors[:max_items]]
        if len(self.errors) > max_items:
            lines.append(f"• ... et {len(self.errors) - max_items} autre(s) erreur(s).")
        return "\n".join(lines)


@dataclass(slots=True)
class RenderedPayload:
    """Output of rendering a validated JSON payload for Discord."""

    mode: str
    content: str | None = None
    embeds: list[discord.Embed] = field(default_factory=list)
    poll: discord.Poll | None = None
    poll_spec: dict[str, Any] | None = None
    view: discord.ui.View | discord.ui.LayoutView | None = None
    components_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    allowed_mentions: discord.AllowedMentions = field(
        default_factory=lambda: discord.AllowedMentions(everyone=False, roles=True, users=True)
    )
    silent: bool = False
    webhook: dict[str, Any] | None = None
    reactions: list[str] = field(default_factory=list)
    live: dict[str, Any] | None = None
    referenced_attachments: set[str] = field(default_factory=set)


# ----------------------------------------------------------------------
# Basic parsers
# ----------------------------------------------------------------------


def parse_json_bytes(raw: bytes) -> dict[str, Any]:
    """Decode UTF-8 JSON bytes and ensure the root element is a JSON object."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise EmbedValidationError(f"Fichier JSON illisible (encodage UTF-8 invalide : {exc}).") from exc

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise EmbedValidationError(
            f"JSON invalide à la ligne {exc.lineno}, colonne {exc.colno} : {exc.msg}."
        ) from exc

    if not isinstance(parsed, dict):
        raise EmbedValidationError("La racine du fichier JSON doit être un objet `{ ... }`.")
    return parsed


def _is_valid_http_url(url: Any) -> bool:
    return isinstance(url, str) and url.startswith(("https://", "http://")) and len(url.strip()) > 8


def _is_valid_media_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if cleaned.startswith("attachment://") and len(cleaned) > len("attachment://"):
        return True
    return _is_valid_http_url(cleaned)


def _extract_attachment_name(url: Any) -> str | None:
    if isinstance(url, str) and url.startswith("attachment://"):
        name = url[len("attachment://") :].strip()
        return name or None
    return None


def _parse_int_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def parse_color(value: Any, *, context: str = "color") -> discord.Color | None:
    """Parse an int (0..0xFFFFFF) or hex string ('#7C3AED') into a discord.Color."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise EmbedValidationError(f"`{context}` doit être un entier ou un code hexadécimal (ex: `#7C3AED`).")
    if isinstance(value, int):
        if not (0 <= value <= 0xFFFFFF):
            raise EmbedValidationError(
                f"`{context}` entier hors limites (attendu entre 0 et 16777215, reçu {value})."
            )
        return discord.Color(value)
    if isinstance(value, str):
        match = _HEX_COLOR_RE.match(value.strip())
        if not match:
            raise EmbedValidationError(
                f"`{context}` hexadécimal invalide (`{value}`). Format attendu : `#7C3AED`."
            )
        return discord.Color(int(match.group(1), 16))
    raise EmbedValidationError(f"`{context}` doit être un entier ou une chaîne hexadécimale.")


def parse_timestamp(value: Any, *, context: str = "timestamp") -> datetime | None:
    """Parse 'now' or an ISO8601 string into an aware UTC datetime."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise EmbedValidationError(f"`{context}` doit être `'now'` ou une date ISO8601 valide.")
    cleaned = value.strip()
    if cleaned.lower() == "now":
        return datetime.now(timezone.utc)
    iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise EmbedValidationError(
            f"`{context}` ISO8601 invalide (`{value}`). Exemple : `2026-01-15T18:30:00Z` ou `now`."
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_emoji_for_poll(raw: Any) -> discord.PartialEmoji | str | None:
    """Safely parse a poll answer emoji without raising."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _CUSTOM_EMOJI_RE.match(cleaned)
    if match:
        animated = bool(match.group(1))
        name = match.group(2)
        emoji_id = int(match.group(3))
        return discord.PartialEmoji(name=name, id=emoji_id, animated=animated)
    return cleaned


# ----------------------------------------------------------------------
# Strict Pre-Send Validator
# ----------------------------------------------------------------------


def _validate_single_embed(
    emb: Any,
    *,
    prefix: str,
    errors: list[str],
    attachments_found: set[str],
) -> int:
    """Validate one embed object and return its character count for Discord's 6000-char limit."""
    if not isinstance(emb, dict):
        errors.append(f"`{prefix}` doit être un objet JSON.")
        return 0

    char_total = 0

    title = emb.get("title")
    if title is not None:
        if not isinstance(title, str):
            errors.append(f"`{prefix}.title` doit être une chaîne de caractères.")
        else:
            if len(title) > MAX_EMBED_TITLE:
                errors.append(
                    f"`{prefix}.title` dépasse la limite Discord ({len(title)}/{MAX_EMBED_TITLE} caractères)."
                )
            char_total += len(title)

    url = emb.get("url")
    if url is not None and not _is_valid_http_url(url):
        errors.append(f"`{prefix}.url` doit être une URL `http://` ou `https://` valide.")

    description = emb.get("description")
    if description is not None:
        if not isinstance(description, str):
            errors.append(f"`{prefix}.description` doit être une chaîne de caractères.")
        else:
            if len(description) > MAX_EMBED_DESC:
                errors.append(
                    f"`{prefix}.description` dépasse la limite Discord ({len(description)}/{MAX_EMBED_DESC} caractères)."
                )
            char_total += len(description)

    if "color" in emb and emb["color"] is not None:
        try:
            parse_color(emb["color"], context=f"{prefix}.color")
        except EmbedValidationError as exc:
            errors.extend(exc.errors)

    if "timestamp" in emb and emb["timestamp"] is not None:
        try:
            parse_timestamp(emb["timestamp"], context=f"{prefix}.timestamp")
        except EmbedValidationError as exc:
            errors.extend(exc.errors)

    author = emb.get("author")
    if author is not None:
        if not isinstance(author, dict):
            errors.append(f"`{prefix}.author` doit être un objet.")
        else:
            aname = author.get("name")
            if not isinstance(aname, str) or not aname.strip():
                errors.append(f"`{prefix}.author.name` est requis et doit être une chaîne non vide.")
            else:
                if len(aname) > MAX_AUTHOR_NAME:
                    errors.append(
                        f"`{prefix}.author.name` dépasse la limite Discord ({len(aname)}/{MAX_AUTHOR_NAME} caractères)."
                    )
                char_total += len(aname)
            if author.get("url") is not None and not _is_valid_http_url(author["url"]):
                errors.append(f"`{prefix}.author.url` doit être une URL HTTP(S) valide.")
            if author.get("icon_url") is not None:
                if not _is_valid_media_url(author["icon_url"]):
                    errors.append(
                        f"`{prefix}.author.icon_url` doit être une URL HTTP(S) ou `attachment://...`."
                    )
                elif att := _extract_attachment_name(author["icon_url"]):
                    attachments_found.add(att)

    footer = emb.get("footer")
    if footer is not None:
        if not isinstance(footer, dict):
            errors.append(f"`{prefix}.footer` doit être un objet.")
        else:
            ftext = footer.get("text")
            if not isinstance(ftext, str) or not ftext.strip():
                errors.append(f"`{prefix}.footer.text` est requis et doit être une chaîne non vide.")
            else:
                if len(ftext) > MAX_FOOTER_TEXT:
                    errors.append(
                        f"`{prefix}.footer.text` dépasse la limite Discord ({len(ftext)}/{MAX_FOOTER_TEXT} caractères)."
                    )
                char_total += len(ftext)
            if footer.get("icon_url") is not None:
                if not _is_valid_media_url(footer["icon_url"]):
                    errors.append(
                        f"`{prefix}.footer.icon_url` doit être une URL HTTP(S) ou `attachment://...`."
                    )
                elif att := _extract_attachment_name(footer["icon_url"]):
                    attachments_found.add(att)

    for media_key in ("thumbnail", "image"):
        media_obj = emb.get(media_key)
        if media_obj is not None:
            if not isinstance(media_obj, dict):
                errors.append(f"`{prefix}.{media_key}` doit être un objet `{{\"url\": \"...\"}}`.")
            else:
                murl = media_obj.get("url")
                if not _is_valid_media_url(murl):
                    errors.append(
                        f"`{prefix}.{media_key}.url` doit être une URL HTTP(S) ou `attachment://...`."
                    )
                elif att := _extract_attachment_name(murl):
                    attachments_found.add(att)

    fields = emb.get("fields")
    if fields is not None:
        if not isinstance(fields, list):
            errors.append(f"`{prefix}.fields` doit être une liste.")
        else:
            if len(fields) > MAX_EMBED_FIELDS:
                errors.append(
                    f"`{prefix}.fields` dépasse la limite Discord ({len(fields)}/{MAX_EMBED_FIELDS} champs)."
                )
            for f_idx, fld in enumerate(fields):
                f_prefix = f"{prefix}.fields[{f_idx}]"
                if not isinstance(fld, dict):
                    errors.append(f"`{f_prefix}` doit être un objet.")
                    continue
                fname = fld.get("name")
                fval = fld.get("value")
                if not isinstance(fname, str) or not fname.strip():
                    errors.append(f"`{f_prefix}.name` est requis et non vide.")
                else:
                    if len(fname) > MAX_FIELD_NAME:
                        errors.append(
                            f"`{f_prefix}.name` dépasse la limite Discord ({len(fname)}/{MAX_FIELD_NAME} caractères)."
                        )
                    char_total += len(fname)
                if not isinstance(fval, str) or not fval.strip():
                    errors.append(f"`{f_prefix}.value` est requis et non vide.")
                else:
                    if len(fval) > MAX_FIELD_VALUE:
                        errors.append(
                            f"`{f_prefix}.value` dépasse la limite Discord ({len(fval)}/{MAX_FIELD_VALUE} caractères)."
                        )
                    char_total += len(fval)
                if "inline" in fld and not isinstance(fld["inline"], bool):
                    errors.append(f"`{f_prefix}.inline` doit être un booléen.")

    if char_total > MAX_EMBED_TOTAL:
        errors.append(
            f"`{prefix}` dépasse la limite de {MAX_EMBED_TOTAL} caractères cumulés ({char_total}/{MAX_EMBED_TOTAL})."
        )

    return char_total


def _validate_component_spec(
    comp: Any,
    *,
    prefix: str,
    errors: list[str],
    attachments_found: set[str],
    in_v2: bool = False,
) -> str | None:
    """Validate an interactive component dict and return its category ('button' or 'select')."""
    if not isinstance(comp, dict):
        errors.append(f"`{prefix}` doit être un objet composant.")
        return None

    ctype = comp.get("type")
    if not isinstance(ctype, str):
        errors.append(f"`{prefix}.type` est requis.")
        return None

    if "required_role_id" in comp and comp["required_role_id"] is not None:
        if _parse_int_id(comp["required_role_id"]) is None:
            errors.append(f"`{prefix}.required_role_id` doit être un ID de rôle Discord valide.")

    if not in_v2 and "row" in comp and comp["row"] is not None:
        row_val = comp["row"]
        if isinstance(row_val, bool) or not isinstance(row_val, int) or not (0 <= row_val <= 4):
            errors.append(f"`{prefix}.row` doit être un entier entre 0 et 4.")

    if ctype == "button":
        style = comp.get("style", "primary")
        if not isinstance(style, str) or style not in VALID_BUTTON_STYLES:
            errors.append(
                f"`{prefix}.style` invalide ({style!r}). Valeurs : {', '.join(sorted(VALID_BUTTON_STYLES))}."
            )
        label = comp.get("label")
        emoji = comp.get("emoji")
        if (not isinstance(label, str) or not label.strip()) and (
            not isinstance(emoji, str) or not emoji.strip()
        ):
            errors.append(f"`{prefix}` (button) doit définir au moins `label` ou `emoji`.")
        if isinstance(label, str) and len(label) > MAX_BUTTON_LABEL:
            errors.append(
                f"`{prefix}.label` dépasse la limite Discord ({len(label)}/{MAX_BUTTON_LABEL} caractères)."
            )

        action = comp.get("action")
        if action is None:
            action = "link" if style == "link" else None
        if not isinstance(action, str) or action not in VALID_BUTTON_ACTIONS:
            errors.append(
                f"`{prefix}.action` invalide ({action!r}). Valeurs : {', '.join(sorted(VALID_BUTTON_ACTIONS))}."
            )
            return "button"

        if style == "link" and action != "link":
            errors.append(f"`{prefix}` : un bouton avec `style: 'link'` doit avoir `action: 'link'`.")
        if action == "link" and style != "link":
            errors.append(f"`{prefix}` : un bouton avec `action: 'link'` doit avoir `style: 'link'`.")

        if action == "link":
            if not _is_valid_http_url(comp.get("url")):
                errors.append(f"`{prefix}.url` est requis et doit être une URL HTTP(S) valide.")
        elif action == "toggle_role":
            if _parse_int_id(comp.get("role_id")) is None:
                errors.append(f"`{prefix}.role_id` est requis (ID de rôle Discord valide).")
        elif action == "ephemeral_embed":
            payload_embed = comp.get("payload_embed")
            if payload_embed is None:
                errors.append(f"`{prefix}.payload_embed` est requis pour l'action `ephemeral_embed`.")
            else:
                _validate_single_embed(
                    payload_embed,
                    prefix=f"{prefix}.payload_embed",
                    errors=errors,
                    attachments_found=attachments_found,
                )
        elif action == "modal":
            if _parse_int_id(comp.get("target_channel_id")) is None:
                errors.append(f"`{prefix}.target_channel_id` est requis pour l'action `modal`.")
            title = comp.get("title", "Formulaire")
            if not isinstance(title, str) or not title.strip() or len(title) > MAX_MODAL_TITLE:
                errors.append(f"`{prefix}.title` doit contenir entre 1 et {MAX_MODAL_TITLE} caractères.")
            mfields = comp.get("modal_fields")
            if not isinstance(mfields, list) or not (1 <= len(mfields) <= MAX_MODAL_FIELDS):
                errors.append(
                    f"`{prefix}.modal_fields` doit être une liste de 1 à {MAX_MODAL_FIELDS} champs."
                )
            else:
                for mf_idx, mf in enumerate(mfields):
                    mf_prefix = f"{prefix}.modal_fields[{mf_idx}]"
                    if not isinstance(mf, dict):
                        errors.append(f"`{mf_prefix}` doit être un objet.")
                        continue
                    mlabel = mf.get("label")
                    if not isinstance(mlabel, str) or not mlabel.strip() or len(mlabel) > MAX_MODAL_LABEL:
                        errors.append(
                            f"`{mf_prefix}.label` est requis (1 à {MAX_MODAL_LABEL} caractères)."
                        )
                    mstyle = mf.get("style", "short")
                    if mstyle not in ("short", "paragraph"):
                        errors.append(f"`{mf_prefix}.style` doit être `'short'` ou `'paragraph'`.")
                    if mf.get("placeholder") is not None and (
                        not isinstance(mf["placeholder"], str) or len(mf["placeholder"]) > 100
                    ):
                        errors.append(f"`{mf_prefix}.placeholder` ne doit pas dépasser 100 caractères.")
                    if "required" in mf and not isinstance(mf["required"], bool):
                        errors.append(f"`{mf_prefix}.required` doit être un booléen.")
                    if "max_length" in mf and mf["max_length"] is not None:
                        ml = mf["max_length"]
                        if isinstance(ml, bool) or not isinstance(ml, int) or not (1 <= ml <= 4000):
                            errors.append(f"`{mf_prefix}.max_length` doit être entre 1 et 4000.")
        elif action == "create_thread":
            if comp.get("parent_channel_id") is not None and _parse_int_id(comp["parent_channel_id"]) is None:
                errors.append(f"`{prefix}.parent_channel_id` doit être un ID de salon valide.")
            staff_ids = comp.get("staff_role_ids")
            if staff_ids is not None:
                if not isinstance(staff_ids, list) or any(_parse_int_id(s) is None for s in staff_ids):
                    errors.append(f"`{prefix}.staff_role_ids` doit être une liste d'IDs de rôles valides.")
            if comp.get("welcome_embed") is not None:
                _validate_single_embed(
                    comp["welcome_embed"],
                    prefix=f"{prefix}.welcome_embed",
                    errors=errors,
                    attachments_found=attachments_found,
                )
        return "button"

    if ctype == "select":
        action = comp.get("action")
        if not isinstance(action, str) or action not in VALID_TEXT_SELECT_ACTIONS:
            errors.append(
                f"`{prefix}.action` invalide ({action!r}). Valeurs : {', '.join(sorted(VALID_TEXT_SELECT_ACTIONS))}."
            )
        if comp.get("placeholder") is not None and (
            not isinstance(comp["placeholder"], str) or len(comp["placeholder"]) > MAX_SELECT_PLACEHOLDER
        ):
            errors.append(
                f"`{prefix}.placeholder` ne doit pas dépasser {MAX_SELECT_PLACEHOLDER} caractères."
            )

        options = comp.get("options")
        if not isinstance(options, list) or not (1 <= len(options) <= MAX_SELECT_OPTIONS):
            errors.append(f"`{prefix}.options` doit contenir entre 1 et {MAX_SELECT_OPTIONS} options.")
            return "select"

        min_v = comp.get("min_values", 1)
        max_v = comp.get("max_values", 1)
        if isinstance(min_v, bool) or not isinstance(min_v, int) or not (0 <= min_v <= len(options)):
            errors.append(f"`{prefix}.min_values` doit être compris entre 0 et {len(options)}.")
        if isinstance(max_v, bool) or not isinstance(max_v, int) or not (1 <= max_v <= len(options)):
            errors.append(f"`{prefix}.max_values` doit être compris entre 1 et {len(options)}.")
        if isinstance(min_v, int) and isinstance(max_v, int) and min_v > max_v:
            errors.append(f"`{prefix}.min_values` ne peut pas dépasser `max_values`.")

        seen_values: set[str] = set()
        for o_idx, opt in enumerate(options):
            o_prefix = f"{prefix}.options[{o_idx}]"
            if not isinstance(opt, dict):
                errors.append(f"`{o_prefix}` doit être un objet.")
                continue
            olabel = opt.get("label")
            oval = opt.get("value")
            if not isinstance(olabel, str) or not olabel.strip() or len(olabel) > 100:
                errors.append(f"`{o_prefix}.label` est requis (1 à 100 caractères).")
            if not isinstance(oval, str) or not oval.strip() or len(oval) > 100:
                errors.append(f"`{o_prefix}.value` est requis (1 à 100 caractères).")
            elif oval in seen_values:
                errors.append(f"`{o_prefix}.value` (`{oval}`) est dupliqué dans ce menu.")
            else:
                seen_values.add(oval)
            if opt.get("description") is not None and (
                not isinstance(opt["description"], str) or len(opt["description"]) > 100
            ):
                errors.append(f"`{o_prefix}.description` ne doit pas dépasser 100 caractères.")

            if action == "role_select":
                if _parse_int_id(opt.get("role_id")) is None:
                    errors.append(f"`{o_prefix}.role_id` est requis pour `role_select`.")
            elif action == "info_select":
                if opt.get("payload_embed") is None:
                    errors.append(f"`{o_prefix}.payload_embed` est requis pour `info_select`.")
                else:
                    _validate_single_embed(
                        opt["payload_embed"],
                        prefix=f"{o_prefix}.payload_embed",
                        errors=errors,
                        attachments_found=attachments_found,
                    )
        return "select"

    if ctype in VALID_NATIVE_SELECT_TYPES:
        action = comp.get("action")
        if not isinstance(action, str) or action not in VALID_NATIVE_SELECT_ACTIONS:
            errors.append(
                f"`{prefix}.action` invalide ({action!r}). Valeurs : {', '.join(sorted(VALID_NATIVE_SELECT_ACTIONS))}."
            )
        if action == "log_selection" and _parse_int_id(comp.get("target_channel_id")) is None:
            errors.append(f"`{prefix}.target_channel_id` est requis pour l'action `log_selection`.")
        if comp.get("placeholder") is not None and (
            not isinstance(comp["placeholder"], str) or len(comp["placeholder"]) > MAX_SELECT_PLACEHOLDER
        ):
            errors.append(
                f"`{prefix}.placeholder` ne doit pas dépasser {MAX_SELECT_PLACEHOLDER} caractères."
            )
        min_v = comp.get("min_values", 1)
        max_v = comp.get("max_values", 1)
        if isinstance(min_v, bool) or not isinstance(min_v, int) or not (0 <= min_v <= 25):
            errors.append(f"`{prefix}.min_values` doit être compris entre 0 et 25.")
        if isinstance(max_v, bool) or not isinstance(max_v, int) or not (1 <= max_v <= 25):
            errors.append(f"`{prefix}.max_values` doit être compris entre 1 et 25.")
        if isinstance(min_v, int) and isinstance(max_v, int) and min_v > max_v:
            errors.append(f"`{prefix}.min_values` ne peut pas dépasser `max_values`.")
        if ctype == "channel_select" and comp.get("channel_types") is not None:
            ctypes = comp["channel_types"]
            if not isinstance(ctypes, list) or any(
                not isinstance(ct, str) or ct not in VALID_CHANNEL_TYPES for ct in ctypes
            ):
                errors.append(
                    f"`{prefix}.channel_types` contient un type inconnu. Autorisés : {', '.join(sorted(VALID_CHANNEL_TYPES))}."
                )
        return "select"

    errors.append(f"`{prefix}.type` inconnu : `{ctype}`.")
    return None


def _validate_classic_action_rows(
    components: list[Any],
    *,
    errors: list[str],
    attachments_found: set[str],
) -> None:
    """Validate classic top-level components list and verify 5-ActionRow packing."""
    row_contents: dict[int, list[str]] = {}
    auto_cursor = 0

    for idx, comp in enumerate(components):
        kind = _validate_component_spec(
            comp,
            prefix=f"components[{idx}]",
            errors=errors,
            attachments_found=attachments_found,
            in_v2=False,
        )
        if kind is None or not isinstance(comp, dict):
            continue

        explicit_row = comp.get("row")
        if explicit_row is not None and isinstance(explicit_row, int) and 0 <= explicit_row <= 4:
            target_row = explicit_row
        else:
            # Find first row that can accommodate this item
            while auto_cursor < MAX_ACTION_ROWS:
                existing = row_contents.get(auto_cursor, [])
                if kind == "select" and not existing:
                    break
                if kind == "button" and len(existing) < 5 and "select" not in existing:
                    break
                auto_cursor += 1
            target_row = auto_cursor

        if target_row >= MAX_ACTION_ROWS:
            errors.append(
                f"`components[{idx}]` dépasse la limite Discord de {MAX_ACTION_ROWS} lignes d'action (`ActionRow`)."
            )
            continue

        bucket = row_contents.setdefault(target_row, [])
        if kind == "select":
            if bucket:
                errors.append(
                    f"`components[{idx}]` : un menu déroulant occupe toute la ligne {target_row} et ne peut pas partager sa ligne."
                )
            else:
                bucket.append("select")
        else:
            if "select" in bucket:
                errors.append(
                    f"`components[{idx}]` : impossible de placer un bouton sur la ligne {target_row} déjà occupée par un menu."
                )
            elif len(bucket) >= 5:
                errors.append(
                    f"`components[{idx}]` : la ligne {target_row} dépasse la limite de 5 boutons."
                )
            else:
                bucket.append("button")


def _validate_v2_blocks(
    blocks: Any,
    *,
    prefix: str,
    inside_container: bool,
    errors: list[str],
    attachments_found: set[str],
    counters: dict[str, int],
) -> None:
    """Recursively validate Components V2 layout blocks and component/character budgets."""
    if not isinstance(blocks, list) or not blocks:
        errors.append(f"`{prefix}` doit être une liste non vide de blocs Components V2.")
        return

    for idx, block in enumerate(blocks):
        b_prefix = f"{prefix}[{idx}]"
        if not isinstance(block, dict):
            errors.append(f"`{b_prefix}` doit être un objet bloc.")
            continue

        btype = block.get("type")
        if not isinstance(btype, str):
            errors.append(f"`{b_prefix}.type` est requis.")
            continue

        if btype == "container":
            if inside_container:
                errors.append(f"`{b_prefix}` : impossible d'imbriquer un `container` dans un autre `container`.")
                continue
            counters["components"] += 1
            if "accent_color" in block and block["accent_color"] is not None:
                try:
                    parse_color(block["accent_color"], context=f"{b_prefix}.accent_color")
                except EmbedValidationError as exc:
                    errors.extend(exc.errors)
            if "spoiler" in block and not isinstance(block["spoiler"], bool):
                errors.append(f"`{b_prefix}.spoiler` doit être un booléen.")
            _validate_v2_blocks(
                block.get("children"),
                prefix=f"{b_prefix}.children",
                inside_container=True,
                errors=errors,
                attachments_found=attachments_found,
                counters=counters,
            )

        elif btype == "text":
            counters["components"] += 1
            content = block.get("content")
            if not isinstance(content, str) or not content.strip():
                errors.append(f"`{b_prefix}.content` est requis et ne peut pas être vide.")
            else:
                counters["text_chars"] += len(content)

        elif btype == "separator":
            counters["components"] += 1
            if "divider" in block and not isinstance(block["divider"], bool):
                errors.append(f"`{b_prefix}.divider` doit être un booléen.")
            spacing = block.get("spacing", "small")
            if spacing not in ("small", "large"):
                errors.append(f"`{b_prefix}.spacing` doit être `'small'` ou `'large'`.")

        elif btype == "section":
            counters["components"] += 1
            raw_texts = block.get("texts") if "texts" in block else block.get("children")
            if not isinstance(raw_texts, list) or not (1 <= len(raw_texts) <= MAX_V2_SECTION_TEXTS):
                errors.append(
                    f"`{b_prefix}.texts` doit contenir entre 1 et {MAX_V2_SECTION_TEXTS} blocs texte."
                )
            else:
                for t_idx, item in enumerate(raw_texts):
                    counters["components"] += 1
                    if isinstance(item, str):
                        if not item.strip():
                            errors.append(f"`{b_prefix}.texts[{t_idx}]` ne peut pas être vide.")
                        else:
                            counters["text_chars"] += len(item)
                    elif isinstance(item, dict) and item.get("type", "text") == "text":
                        txt = item.get("content")
                        if not isinstance(txt, str) or not txt.strip():
                            errors.append(f"`{b_prefix}.texts[{t_idx}].content` ne peut pas être vide.")
                        else:
                            counters["text_chars"] += len(txt)
                    else:
                        errors.append(f"`{b_prefix}.texts[{t_idx}]` doit être une chaîne ou un bloc `text`.")

            acc = block.get("accessory")
            if not isinstance(acc, dict):
                errors.append(f"`{b_prefix}.accessory` est requis (`thumbnail` ou `button`).")
            else:
                counters["components"] += 1
                atype = acc.get("type")
                if atype == "thumbnail":
                    turl = acc.get("url")
                    if not _is_valid_media_url(turl):
                        errors.append(
                            f"`{b_prefix}.accessory.url` doit être une URL HTTP(S) ou `attachment://...`."
                        )
                    elif att := _extract_attachment_name(turl):
                        attachments_found.add(att)
                    if acc.get("description") is not None and (
                        not isinstance(acc["description"], str) or len(acc["description"]) > 1024
                    ):
                        errors.append(f"`{b_prefix}.accessory.description` invalide (max 1024 caractères).")
                    if "spoiler" in acc and not isinstance(acc["spoiler"], bool):
                        errors.append(f"`{b_prefix}.accessory.spoiler` doit être un booléen.")
                elif atype == "button":
                    _validate_component_spec(
                        acc,
                        prefix=f"{b_prefix}.accessory",
                        errors=errors,
                        attachments_found=attachments_found,
                        in_v2=True,
                    )
                else:
                    errors.append(f"`{b_prefix}.accessory.type` doit être `'thumbnail'` ou `'button'`.")

        elif btype == "gallery":
            counters["components"] += 1
            items = block.get("items") if "items" in block else block.get("media")
            if not isinstance(items, list) or not (1 <= len(items) <= MAX_V2_GALLERY_ITEMS):
                errors.append(
                    f"`{b_prefix}.items` doit contenir entre 1 et {MAX_V2_GALLERY_ITEMS} médias."
                )
            else:
                for g_idx, gitem in enumerate(items):
                    g_prefix = f"{b_prefix}.items[{g_idx}]"
                    if not isinstance(gitem, dict):
                        errors.append(f"`{g_prefix}` doit être un objet.")
                        continue
                    gurl = gitem.get("url")
                    if not _is_valid_media_url(gurl):
                        errors.append(
                            f"`{g_prefix}.url` doit être une URL HTTP(S) ou `attachment://...`."
                        )
                    elif att := _extract_attachment_name(gurl):
                        attachments_found.add(att)
                    if gitem.get("description") is not None and (
                        not isinstance(gitem["description"], str) or len(gitem["description"]) > 256
                    ):
                        errors.append(f"`{g_prefix}.description` ne doit pas dépasser 256 caractères.")
                    if "spoiler" in gitem and not isinstance(gitem["spoiler"], bool):
                        errors.append(f"`{g_prefix}.spoiler` doit être un booléen.")

        elif btype == "file":
            counters["components"] += 1
            media = block.get("media")
            if not isinstance(media, str) or not media.startswith("attachment://"):
                errors.append(
                    f"`{b_prefix}.media` est requis et doit commencer par `attachment://nom_du_fichier.ext`."
                )
            elif att := _extract_attachment_name(media):
                attachments_found.add(att)
            else:
                errors.append(f"`{b_prefix}.media` ne contient aucun nom de fichier après `attachment://`.")
            if "spoiler" in block and not isinstance(block["spoiler"], bool):
                errors.append(f"`{b_prefix}.spoiler` doit être un booléen.")

        elif btype == "action_row":
            counters["components"] += 1
            items = block.get("components") if "components" in block else block.get("children")
            if not isinstance(items, list) or not items:
                errors.append(f"`{b_prefix}.components` doit contenir 1 à 5 boutons ou 1 menu déroulant.")
            else:
                kinds: list[str] = []
                for c_idx, child in enumerate(items):
                    counters["components"] += 1
                    kind = _validate_component_spec(
                        child,
                        prefix=f"{b_prefix}.components[{c_idx}]",
                        errors=errors,
                        attachments_found=attachments_found,
                        in_v2=True,
                    )
                    if kind:
                        kinds.append(kind)
                if "select" in kinds and len(items) > 1:
                    errors.append(
                        f"`{b_prefix}` : un menu déroulant doit être seul dans son `action_row`."
                    )
                elif len(items) > 5:
                    errors.append(f"`{b_prefix}` : un `action_row` accepte au maximum 5 boutons.")
        else:
            errors.append(f"`{b_prefix}.type` inconnu en mode V2 : `{btype}`.")


def validate_payload(
    data: dict[str, Any],
    *,
    available_attachments: set[str] | None = None,
) -> list[str]:
    """Strictly validate an embed engine JSON payload against Discord limits and rules."""
    errors: list[str] = []
    attachments_found: set[str] = set()

    mode = data.get("mode", "classic")
    if mode not in ("classic", "v2"):
        errors.append(f"`mode` invalide ({mode!r}). Valeurs acceptées : `'classic'` ou `'v2'`.")
        return errors

    # Mutual exclusions
    if mode == "v2":
        if data.get("content") is not None:
            errors.append("En mode `v2`, le champ `content` est interdit par Discord (utilisez des blocs `text`).")
        if data.get("embeds"):
            errors.append("En mode `v2`, le champ `embeds` est interdit par Discord (utilisez `container`/`text`).")
        if data.get("poll") is not None:
            errors.append("En mode `v2`, le champ `poll` est incompatible avec Components V2.")
        if data.get("components"):
            errors.append(
                "En mode `v2`, placez vos boutons/menus dans des blocs `action_row` (ou `section.accessory`) au sein de `layout`."
            )

    if data.get("poll") is not None and data.get("webhook") is not None:
        errors.append("`poll` est incompatible avec `webhook` (Discord n'autorise pas les sondages via webhook).")

    # Global options
    webhook = data.get("webhook")
    if webhook is not None:
        if not isinstance(webhook, dict):
            errors.append("`webhook` doit être un objet `{\"name\": ..., \"avatar_url\": ...}`.")
        else:
            wname = webhook.get("name")
            if wname is not None and (not isinstance(wname, str) or not (1 <= len(wname.strip()) <= 80)):
                errors.append("`webhook.name` doit contenir entre 1 et 80 caractères.")
            wavatar = webhook.get("avatar_url")
            if wavatar is not None and not _is_valid_http_url(wavatar):
                errors.append("`webhook.avatar_url` doit être une URL HTTP(S) valide.")

    reactions = data.get("reactions")
    if reactions is not None:
        if not isinstance(reactions, list) or any(not isinstance(r, str) or not r.strip() for r in reactions):
            errors.append("`reactions` doit être une liste de chaînes d'emojis non vides.")

    if "silent" in data and data["silent"] is not None and not isinstance(data["silent"], bool):
        errors.append("`silent` doit être un booléen (`true` ou `false`).")

    am = data.get("allowed_mentions")
    if am is not None:
        if not isinstance(am, dict):
            errors.append("`allowed_mentions` doit être un objet.")
        else:
            for key in ("roles", "users", "everyone"):
                if key in am and not isinstance(am[key], bool):
                    errors.append(f"`allowed_mentions.{key}` doit être un booléen.")

    live = data.get("live")
    if live is not None:
        if not isinstance(live, dict):
            errors.append("`live` doit être un objet.")
        else:
            interval = live.get("interval_seconds", 120)
            if isinstance(interval, bool) or not isinstance(interval, int) or interval < 30:
                errors.append("`live.interval_seconds` doit être un entier >= 30 secondes.")
            colors = live.get("colors")
            if colors is not None:
                if not isinstance(colors, dict):
                    errors.append("`live.colors` doit être un objet `{\"active\": ..., \"inactive\": ...}`.")
                else:
                    for ck in ("active", "inactive"):
                        if colors.get(ck) is not None:
                            try:
                                parse_color(colors[ck], context=f"live.colors.{ck}")
                            except EmbedValidationError as exc:
                                errors.extend(exc.errors)

    # Mode-specific validation
    if mode == "classic":
        content = data.get("content")
        if content is not None:
            if not isinstance(content, str):
                errors.append("`content` doit être une chaîne de caractères ou `null`.")
            elif len(content) > MAX_CONTENT_LEN:
                errors.append(
                    f"`content` dépasse la limite Discord ({len(content)}/{MAX_CONTENT_LEN} caractères)."
                )

        embeds = data.get("embeds")
        total_embed_chars = 0
        if embeds is not None:
            if not isinstance(embeds, list):
                errors.append("`embeds` doit être une liste d'objets embed.")
            else:
                if len(embeds) > MAX_EMBEDS:
                    errors.append(f"`embeds` dépasse la limite Discord ({len(embeds)}/{MAX_EMBEDS} embeds).")
                for idx, emb in enumerate(embeds):
                    total_embed_chars += _validate_single_embed(
                        emb,
                        prefix=f"embeds[{idx}]",
                        errors=errors,
                        attachments_found=attachments_found,
                    )
                if len(embeds) > 1 and total_embed_chars > MAX_EMBED_TOTAL:
                    errors.append(
                        f"La somme de tous les embeds dépasse la limite Discord ({total_embed_chars}/{MAX_EMBED_TOTAL} caractères)."
                    )

        poll = data.get("poll")
        if poll is not None:
            if not isinstance(poll, dict):
                errors.append("`poll` doit être un objet.")
            else:
                q = poll.get("question")
                if not isinstance(q, str) or not q.strip():
                    errors.append("`poll.question` est requis et ne peut pas être vide.")
                elif len(q) > MAX_POLL_QUESTION:
                    errors.append(
                        f"`poll.question` dépasse la limite Discord ({len(q)}/{MAX_POLL_QUESTION} caractères)."
                    )
                dur = poll.get("duration_hours", 24)
                if isinstance(dur, bool) or not isinstance(dur, int) or not (MIN_POLL_HOURS <= dur <= MAX_POLL_HOURS):
                    errors.append(
                        f"`poll.duration_hours` doit être un entier entre {MIN_POLL_HOURS} et {MAX_POLL_HOURS}."
                    )
                if "multiple" in poll and not isinstance(poll["multiple"], bool):
                    errors.append("`poll.multiple` doit être un booléen.")
                answers = poll.get("answers")
                if not isinstance(answers, list) or not (1 <= len(answers) <= MAX_POLL_ANSWERS):
                    errors.append(
                        f"`poll.answers` doit être une liste de 1 à {MAX_POLL_ANSWERS} réponses."
                    )
                else:
                    for a_idx, ans in enumerate(answers):
                        if not isinstance(ans, dict):
                            errors.append(f"`poll.answers[{a_idx}]` doit être un objet.")
                            continue
                        atext = ans.get("text")
                        if not isinstance(atext, str) or not atext.strip():
                            errors.append(f"`poll.answers[{a_idx}].text` est requis et non vide.")
                        elif len(atext) > MAX_POLL_ANSWER_TEXT:
                            errors.append(
                                f"`poll.answers[{a_idx}].text` dépasse la limite Discord ({len(atext)}/{MAX_POLL_ANSWER_TEXT} caractères)."
                            )

        components = data.get("components")
        if components is not None:
            if not isinstance(components, list):
                errors.append("`components` doit être une liste.")
            else:
                _validate_classic_action_rows(
                    components, errors=errors, attachments_found=attachments_found
                )

        has_content = isinstance(content, str) and bool(content.strip())
        has_embeds = isinstance(embeds, list) and len(embeds) > 0
        has_poll = isinstance(poll, dict)
        has_comps = isinstance(components, list) and len(components) > 0
        has_files = bool(available_attachments)
        if not (has_content or has_embeds or has_poll or has_comps or has_files):
            errors.append(
                "Le message est vide : définissez au moins `content`, `embeds`, `poll`, `components` ou joignez un fichier."
            )

    else:  # mode == "v2"
        counters = {"components": 0, "text_chars": 0}
        _validate_v2_blocks(
            data.get("layout"),
            prefix="layout",
            inside_container=False,
            errors=errors,
            attachments_found=attachments_found,
            counters=counters,
        )
        if counters["components"] > MAX_V2_COMPONENTS:
            errors.append(
                f"Le layout V2 dépasse la limite Discord de {MAX_V2_COMPONENTS} composants ({counters['components']}/{MAX_V2_COMPONENTS})."
            )
        if counters["text_chars"] > MAX_V2_TEXT_TOTAL:
            errors.append(
                f"Le total des blocs `text` en V2 dépasse la limite Discord ({counters['text_chars']}/{MAX_V2_TEXT_TOTAL} caractères)."
            )

    if available_attachments is not None and attachments_found:
        missing = sorted(attachments_found - available_attachments)
        if missing:
            errors.append(
                "Pièce(s) jointe(s) référencée(s) par `attachment://` manquante(s) : "
                + ", ".join(f"`{name}`" for name in missing)
            )

    return errors


def validate_or_raise(
    data: dict[str, Any],
    *,
    available_attachments: set[str] | None = None,
) -> None:
    """Validate payload and raise EmbedValidationError if any rule fails."""
    errors = validate_payload(data, available_attachments=available_attachments)
    if errors:
        raise EmbedValidationError(errors)


def extract_referenced_attachments(data: Any) -> set[str]:
    """Recursively collect all filenames referenced via 'attachment://name' in a JSON object."""
    found: set[str] = set()
    if isinstance(data, str):
        if name := _extract_attachment_name(data):
            found.add(name)
    elif isinstance(data, list):
        for item in data:
            found.update(extract_referenced_attachments(item))
    elif isinstance(data, dict):
        for val in data.values():
            found.update(extract_referenced_attachments(val))
    return found


def has_live_tokens(data: Any) -> bool:
    """Return True if any string inside the payload contains dynamic {{...}} placeholders."""
    if isinstance(data, str):
        return bool(_LIVE_TOKEN_RE.search(data))
    if isinstance(data, list):
        return any(has_live_tokens(item) for item in data)
    if isinstance(data, dict):
        return any(has_live_tokens(val) for val in data.values())
    return False


# ----------------------------------------------------------------------
# Dynamic Variables & Live Status Resolution
# ----------------------------------------------------------------------


async def _check_systemd_service(service_name: str, allowed_services: frozenset[str]) -> str:
    """Safely check systemd unit status for whitelisted service names only."""
    if service_name not in allowed_services:
        logger.warning(
            "Service '%s' ignoré car absent de ALLOWED_MONITORED_SERVICES.",
            service_name,
        )
        return "OFFLINE"

    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            "is-active",
            service_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
    except (FileNotFoundError, OSError, asyncio.TimeoutError):
        return "OFFLINE"

    if proc.returncode == 0 and stdout.decode("utf-8", errors="ignore").strip() == "active":
        return "OPERATIONAL"
    return "OFFLINE"


def _read_vps_metrics() -> tuple[str, str]:
    """Read VPS CPU & RAM percentages safely via psutil."""
    if psutil is None:
        return "N/A", "N/A"
    try:
        cpu = round(psutil.cpu_percent(interval=0.1))
        ram = round(psutil.virtual_memory().percent)
        return f"{cpu}%", f"{ram}%"
    except Exception:
        return "N/A", "N/A"


def _collect_service_names(obj: Any, out: set[str]) -> None:
    if isinstance(obj, str):
        out.update(_SERVICE_VAR_RE.findall(obj))
    elif isinstance(obj, list):
        for item in obj:
            _collect_service_names(item, out)
    elif isinstance(obj, dict):
        for val in obj.values():
            _collect_service_names(val, out)


def _replace_tokens_recursive(obj: Any, replacements: dict[str, str], service_statuses: dict[str, str]) -> Any:
    if isinstance(obj, str):
        text = obj
        for token, val in replacements.items():
            if token in text:
                text = text.replace(token, val)
        if "{{service_status:" in text:
            text = _SERVICE_VAR_RE.sub(
                lambda m: service_statuses.get(m.group(1), "OFFLINE"),
                text,
            )
        return text
    if isinstance(obj, list):
        return [_replace_tokens_recursive(item, replacements, service_statuses) for item in obj]
    if isinstance(obj, dict):
        return {
            key: _replace_tokens_recursive(val, replacements, service_statuses)
            for key, val in obj.items()
        }
    return obj


async def resolve_live_variables(
    data: dict[str, Any],
    *,
    guild: discord.Guild | None,
    allowed_services: frozenset[str],
) -> tuple[dict[str, Any], bool]:
    """Deep-copy data, resolve all dynamic placeholders, and switch live active/inactive color."""
    resolved = copy.deepcopy(data)

    service_names: set[str] = set()
    _collect_service_names(resolved, service_names)

    service_statuses: dict[str, str] = {}
    if service_names:
        results = await asyncio.gather(
            *(_check_systemd_service(name, allowed_services) for name in sorted(service_names))
        )
        service_statuses = dict(zip(sorted(service_names), results))

    any_offline = any(status != "OPERATIONAL" for status in service_statuses.values())

    raw_dump = json.dumps(resolved, ensure_ascii=False)
    cpu_str = "N/A"
    ram_str = "N/A"
    if "{{vps_cpu}}" in raw_dump or "{{vps_ram}}" in raw_dump:
        cpu_str, ram_str = await asyncio.to_thread(_read_vps_metrics)

    member_count = str(guild.member_count or len(guild.members)) if guild else "0"
    boost_count = str(getattr(guild, "premium_subscription_count", 0) or 0) if guild else "0"

    replacements = {
        "{{last_sync}}": f"<t:{int(time.time())}:R>",
        "{{member_count}}": member_count,
        "{{boost_count}}": boost_count,
        "{{vps_cpu}}": cpu_str,
        "{{vps_ram}}": ram_str,
    }

    resolved = _replace_tokens_recursive(resolved, replacements, service_statuses)

    live_cfg = resolved.get("live")
    if isinstance(live_cfg, dict):
        colors_cfg = live_cfg.get("colors")
        if isinstance(colors_cfg, dict):
            chosen_color = colors_cfg.get("inactive") if any_offline else colors_cfg.get("active")
            if chosen_color is not None:
                mode = resolved.get("mode", "classic")
                if mode == "classic" and isinstance(resolved.get("embeds"), list) and resolved["embeds"]:
                    if isinstance(resolved["embeds"][0], dict):
                        resolved["embeds"][0]["color"] = chosen_color
                elif mode == "v2" and isinstance(resolved.get("layout"), list):
                    for block in resolved["layout"]:
                        if isinstance(block, dict) and block.get("type") == "container":
                            block["accent_color"] = chosen_color
                            break

    return resolved, any_offline


# ----------------------------------------------------------------------
# Builders (Classic & Components V2)
# ----------------------------------------------------------------------


def build_embed_from_dict(spec: dict[str, Any]) -> discord.Embed:
    """Build a discord.Embed instance from a validated dictionary specification."""
    color = parse_color(spec.get("color"), context="embed.color")
    timestamp = parse_timestamp(spec.get("timestamp"), context="embed.timestamp")

    embed = discord.Embed(
        title=spec.get("title"),
        url=spec.get("url"),
        description=spec.get("description"),
        color=color,
        timestamp=timestamp,
    )

    author = spec.get("author")
    if isinstance(author, dict) and author.get("name"):
        embed.set_author(
            name=author["name"],
            url=author.get("url"),
            icon_url=author.get("icon_url"),
        )

    footer = spec.get("footer")
    if isinstance(footer, dict) and footer.get("text"):
        embed.set_footer(
            text=footer["text"],
            icon_url=footer.get("icon_url"),
        )

    thumb = spec.get("thumbnail")
    if isinstance(thumb, dict) and thumb.get("url"):
        embed.set_thumbnail(url=thumb["url"])

    image = spec.get("image")
    if isinstance(image, dict) and image.get("url"):
        embed.set_image(url=image["url"])

    for fld in spec.get("fields") or []:
        if isinstance(fld, dict):
            embed.add_field(
                name=fld["name"],
                value=fld["value"],
                inline=bool(fld.get("inline", False)),
            )

    return embed


def build_poll_from_dict(spec: dict[str, Any]) -> discord.Poll:
    """Build a native discord.Poll object from a validated dictionary specification."""
    duration_hours = int(spec.get("duration_hours", 24))
    poll = discord.Poll(
        question=spec["question"],
        duration=timedelta(hours=duration_hours),
        multiple=bool(spec.get("multiple", False)),
    )
    for ans in spec.get("answers", []):
        emoji = parse_emoji_for_poll(ans.get("emoji"))
        poll.add_answer(text=ans["text"], emoji=emoji)
    return poll


def build_poll_preview_embed(spec: dict[str, Any]) -> discord.Embed:
    """Build an informational preview embed representing a native Poll in ephemeral previews."""
    duration = int(spec.get("duration_hours", 24))
    multiple = "Oui" if spec.get("multiple", False) else "Non"
    lines = []
    for idx, ans in enumerate(spec.get("answers", []), start=1):
        emoji = f"{ans['emoji']} " if ans.get("emoji") else ""
        lines.append(f"`{idx}.` {emoji}{ans['text']}")

    embed = discord.Embed(
        title=f"📊 Aperçu du sondage : {spec['question']}",
        description="\n".join(lines) or "*Aucune option*",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Durée", value=f"{duration} heure(s)", inline=True)
    embed.add_field(name="Choix multiple", value=multiple, inline=True)
    embed.set_footer(text="Discord interdit les sondages natifs en aperçu éphémère — le vrai sondage sera publié avec /embed send.")
    return embed


def build_allowed_mentions(spec: dict[str, Any] | None) -> discord.AllowedMentions:
    """Build discord.AllowedMentions with everyone=False by default for safety."""
    if not isinstance(spec, dict):
        return discord.AllowedMentions(everyone=False, roles=True, users=True)
    return discord.AllowedMentions(
        everyone=bool(spec.get("everyone", False)),
        roles=bool(spec.get("roles", True)),
        users=bool(spec.get("users", True)),
    )


def build_classic_payload(
    data: dict[str, Any],
    *,
    preview: bool = False,
) -> RenderedPayload:
    """Render a Classic mode payload (content, embeds, poll, interactive View)."""
    from utils.embed_views import build_classic_view

    embeds = [build_embed_from_dict(e) for e in (data.get("embeds") or [])]
    poll_spec = data.get("poll")
    poll = build_poll_from_dict(poll_spec) if isinstance(poll_spec, dict) else None

    components_spec = data.get("components") or []
    view, components_map = build_classic_view(components_spec, preview=preview)

    return RenderedPayload(
        mode="classic",
        content=data.get("content"),
        embeds=embeds,
        poll=poll,
        poll_spec=poll_spec if isinstance(poll_spec, dict) else None,
        view=view,
        components_map=components_map,
        allowed_mentions=build_allowed_mentions(data.get("allowed_mentions")),
        silent=bool(data.get("silent", False)),
        webhook=data.get("webhook") if isinstance(data.get("webhook"), dict) else None,
        reactions=[str(r).strip() for r in (data.get("reactions") or []) if str(r).strip()],
        live=data.get("live") if isinstance(data.get("live"), dict) else None,
        referenced_attachments=extract_referenced_attachments(data),
    )


def _build_v2_component_list(
    blocks: list[dict[str, Any]],
    *,
    preview: bool,
    components_map: dict[str, dict[str, Any]],
    counter: list[int],
) -> list[discord.ui.Item[Any]]:
    """Recursively instantiate Components V2 UI items from JSON blocks."""
    from utils.embed_views import build_interactive_item

    items: list[discord.ui.Item[Any]] = []
    for block in blocks:
        btype = block["type"]
        if btype == "container":
            children = _build_v2_component_list(
                block.get("children") or [],
                preview=preview,
                components_map=components_map,
                counter=counter,
            )
            accent = parse_color(block.get("accent_color"), context="container.accent_color")
            container = discord.ui.Container(
                *children,
                accent_colour=accent,
                spoiler=bool(block.get("spoiler", False)),
            )
            items.append(container)

        elif btype == "text":
            items.append(discord.ui.TextDisplay(block["content"]))

        elif btype == "separator":
            spacing_str = block.get("spacing", "small")
            spacing = (
                discord.SeparatorSpacing.large
                if spacing_str == "large"
                else discord.SeparatorSpacing.small
            )
            items.append(
                discord.ui.Separator(
                    visible=bool(block.get("divider", True)),
                    spacing=spacing,
                )
            )

        elif btype == "section":
            raw_texts = block.get("texts") if "texts" in block else block.get("children", [])
            text_items: list[discord.ui.TextDisplay] = []
            for t in raw_texts:
                if isinstance(t, str):
                    text_items.append(discord.ui.TextDisplay(t))
                else:
                    text_items.append(discord.ui.TextDisplay(t["content"]))

            acc = block["accessory"]
            if acc["type"] == "thumbnail":
                accessory: discord.ui.Item[Any] = discord.ui.Thumbnail(
                    acc["url"],
                    description=acc.get("description"),
                    spoiler=bool(acc.get("spoiler", False)),
                )
            else:
                accessory, cid, cfg = build_interactive_item(
                    acc,
                    idx=counter[0],
                    preview=preview,
                    allow_row=False,
                )
                counter[0] += 1
                if cid and cfg is not None:
                    components_map[cid] = cfg

            items.append(discord.ui.Section(*text_items, accessory=accessory))

        elif btype == "gallery":
            raw_media = block.get("items") if "items" in block else block.get("media", [])
            gallery_items = [
                discord.MediaGalleryItem(
                    media=m["url"],
                    description=m.get("description"),
                    spoiler=bool(m.get("spoiler", False)),
                )
                for m in raw_media
            ]
            items.append(discord.ui.MediaGallery(*gallery_items))

        elif btype == "file":
            items.append(
                discord.ui.File(
                    media=block["media"],
                    spoiler=bool(block.get("spoiler", False)),
                )
            )

        elif btype == "action_row":
            raw_children = block.get("components") if "components" in block else block.get("children", [])
            row_items: list[discord.ui.Item[Any]] = []
            for child in raw_children:
                ui_item, cid, cfg = build_interactive_item(
                    child,
                    idx=counter[0],
                    preview=preview,
                    allow_row=False,
                )
                counter[0] += 1
                if cid and cfg is not None:
                    components_map[cid] = cfg
                row_items.append(ui_item)
            items.append(discord.ui.ActionRow(*row_items))

    return items


def build_v2_payload(
    data: dict[str, Any],
    *,
    preview: bool = False,
) -> RenderedPayload:
    """Render a Components V2 payload using discord.ui.LayoutView."""
    components_map: dict[str, dict[str, Any]] = {}
    counter = [0]
    top_items = _build_v2_component_list(
        data.get("layout") or [],
        preview=preview,
        components_map=components_map,
        counter=counter,
    )

    layout_view = discord.ui.LayoutView(timeout=None)
    for item in top_items:
        layout_view.add_item(item)

    return RenderedPayload(
        mode="v2",
        view=layout_view,
        components_map=components_map,
        allowed_mentions=build_allowed_mentions(data.get("allowed_mentions")),
        silent=bool(data.get("silent", False)),
        webhook=data.get("webhook") if isinstance(data.get("webhook"), dict) else None,
        reactions=[str(r).strip() for r in (data.get("reactions") or []) if str(r).strip()],
        live=data.get("live") if isinstance(data.get("live"), dict) else None,
        referenced_attachments=extract_referenced_attachments(data),
    )


def render_payload(
    data: dict[str, Any],
    *,
    preview: bool = False,
) -> RenderedPayload:
    """Render either a Classic or Components V2 payload from a validated dict."""
    mode = data.get("mode", "classic")
    if mode == "v2":
        return build_v2_payload(data, preview=preview)
    return build_classic_payload(data, preview=preview)


# ----------------------------------------------------------------------
# Fallback JSON Reconstruction for /embed export
# ----------------------------------------------------------------------


def _embed_to_dict(embed: discord.Embed) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if embed.title:
        out["title"] = embed.title
    if embed.url:
        out["url"] = embed.url
    if embed.description:
        out["description"] = embed.description
    if embed.color is not None:
        out["color"] = f"#{embed.color.value:06X}"
    if embed.timestamp is not None:
        out["timestamp"] = embed.timestamp.isoformat()
    if embed.author and embed.author.name:
        author_dict: dict[str, Any] = {"name": embed.author.name}
        if embed.author.url:
            author_dict["url"] = embed.author.url
        if embed.author.icon_url:
            author_dict["icon_url"] = embed.author.icon_url
        out["author"] = author_dict
    if embed.footer and embed.footer.text:
        footer_dict: dict[str, Any] = {"text": embed.footer.text}
        if embed.footer.icon_url:
            footer_dict["icon_url"] = embed.footer.icon_url
        out["footer"] = footer_dict
    if embed.thumbnail and embed.thumbnail.url:
        out["thumbnail"] = {"url": embed.thumbnail.url}
    if embed.image and embed.image.url:
        out["image"] = {"url": embed.image.url}
    if embed.fields:
        out["fields"] = [
            {"name": f.name, "value": f.value, "inline": bool(f.inline)}
            for f in embed.fields
        ]
    return out


def reconstruct_json_from_message(message: discord.Message) -> dict[str, Any]:
    """Reconstruct an approximate JSON payload from an arbitrary Discord message."""
    payload: dict[str, Any] = {"mode": "classic"}
    if message.content:
        payload["content"] = message.content
    if message.embeds:
        payload["embeds"] = [_embed_to_dict(e) for e in message.embeds]

    if message.poll is not None:
        answers = []
        for ans in message.poll.answers:
            item: dict[str, Any] = {"text": ans.text}
            if ans.emoji is not None:
                item["emoji"] = str(ans.emoji)
            answers.append(item)
        payload["poll"] = {
            "question": message.poll.question,
            "multiple": message.poll.multiple,
            "answers": answers,
        }

    link_components: list[dict[str, Any]] = []
    for row_idx, row in enumerate(getattr(message, "components", []) or []):
        for child in getattr(row, "children", []) or []:
            url = getattr(child, "url", None)
            if url:
                btn: dict[str, Any] = {
                    "type": "button",
                    "style": "link",
                    "action": "link",
                    "url": url,
                    "row": row_idx,
                }
                if getattr(child, "label", None):
                    btn["label"] = child.label
                if getattr(child, "emoji", None):
                    btn["emoji"] = str(child.emoji)
                link_components.append(btn)
    if link_components:
        payload["components"] = link_components

    if message.reactions:
        payload["reactions"] = [str(r.emoji) for r in message.reactions]

    return payload
