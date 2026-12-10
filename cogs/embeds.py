"""Slash command group /embed, webhook publishing, live loop, and scheduled embed loop."""

from __future__ import annotations

import io
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.embed_engine import (
    EmbedValidationError,
    RenderedPayload,
    build_poll_preview_embed,
    has_live_tokens,
    parse_json_bytes,
    reconstruct_json_from_message,
    render_payload,
    resolve_live_variables,
    validate_or_raise,
)
from utils.embed_prompt_template import generate_ai_spec_markdown
from utils.embed_views import handle_embed_interaction
from utils.helpers import admin_only_check, format_ts, truncate

if TYPE_CHECKING:
    from bot import WatcherBot

logger = logging.getLogger("watcher.embeds")

MAX_JSON_UPLOAD_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024  # 25 MiB

TargetChannel = (
    discord.TextChannel
    | discord.Thread
    | discord.VoiceChannel
    | discord.StageChannel
)


def _paris_tz() -> timezone | ZoneInfo:
    try:
        return ZoneInfo("Europe/Paris")
    except ZoneInfoNotFoundError:  # pragma: no cover
        return timezone(timedelta(hours=1))


def _parse_snowflake(raw: str, *, field_name: str = "message_id") -> int:
    cleaned = raw.strip()
    if not cleaned.isdigit():
        raise EmbedValidationError(
            f"`{field_name}` invalide (`{raw}`). Indiquez un identifiant numérique Discord valide."
        )
    value = int(cleaned)
    if value <= 0:
        raise EmbedValidationError(f"`{field_name}` doit être un identifiant positif.")
    return value


async def _read_json_attachment(attachment: discord.Attachment) -> dict[str, Any]:
    if attachment.size > MAX_JSON_UPLOAD_BYTES:
        raise EmbedValidationError(
            f"Le fichier `{attachment.filename}` est trop volumineux (max 2 Mo)."
        )
    raw = await attachment.read()
    return parse_json_bytes(raw)


async def _read_extra_files(
    attachments: list[discord.Attachment | None],
) -> list[tuple[str, bytes]]:
    blobs: list[tuple[str, bytes]] = []
    seen_names: set[str] = set()
    for att in attachments:
        if att is None:
            continue
        if att.size > MAX_ATTACHMENT_BYTES:
            raise EmbedValidationError(
                f"La pièce jointe `{att.filename}` dépasse la limite de 25 Mo."
            )
        if att.filename in seen_names:
            raise EmbedValidationError(
                f"Nom de pièce jointe en double : `{att.filename}`."
            )
        seen_names.add(att.filename)
        data = await att.read()
        blobs.append((att.filename, data))
    return blobs


def _to_discord_files(blobs: list[tuple[str, bytes]]) -> list[discord.File]:
    return [discord.File(io.BytesIO(data), filename=name) for name, data in blobs]


class EmbedsCog(commands.Cog):
    """Comprehensive Discord Embed, Components V2, Poll, Template & Live engine."""

    embed_group = app_commands.Group(
        name="embed",
        description="Moteur complet de création, gestion et interactivité de messages Discord",
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: WatcherBot) -> None:
        self.bot = bot
        self.live_update_loop.start()
        self.scheduled_embeds_loop.start()

    async def cog_unload(self) -> None:
        self.live_update_loop.cancel()
        self.scheduled_embeds_loop.cancel()

    # ------------------------------------------------------------------
    # Persistent component interaction listener
    # ------------------------------------------------------------------

    @commands.Cog.listener("on_interaction")
    async def on_embed_component_interaction(self, interaction: discord.Interaction) -> None:
        await handle_embed_interaction(self.bot, interaction)

    # ------------------------------------------------------------------
    # Webhook, send, edit, and reaction helpers
    # ------------------------------------------------------------------

    async def _get_or_create_webhook(self, channel: discord.abc.GuildChannel) -> discord.Webhook:
        base_channel = channel.parent if isinstance(channel, discord.Thread) else channel
        if not hasattr(base_channel, "webhooks"):
            raise EmbedValidationError(
                "Les webhooks ne sont pas supportés dans ce type de salon."
            )

        try:
            existing = await base_channel.webhooks()  # type: ignore[union-attr]
        except discord.Forbidden as exc:
            raise EmbedValidationError(
                "Permission `Manage Webhooks` manquante pour gérer un webhook sur ce salon."
            ) from exc

        bot_id = self.bot.user.id if self.bot.user else None
        for wh in existing:
            if wh.user and bot_id and wh.user.id == bot_id:
                return wh

        try:
            return await base_channel.create_webhook(  # type: ignore[union-attr]
                name="Watcher Embeds",
                reason="Webhook géré par le moteur d'embeds Watcher",
            )
        except discord.Forbidden as exc:
            raise EmbedValidationError(
                "Permission `Manage Webhooks` insuffisante pour créer un webhook sur ce salon."
            ) from exc

    async def _add_reactions_safe(
        self,
        message: discord.Message,
        reactions: list[str],
    ) -> list[str]:
        warnings: list[str] = []
        for emoji in reactions:
            try:
                await message.add_reaction(emoji)
            except (discord.HTTPException, discord.Forbidden, TypeError) as exc:
                warnings.append(f"Réaction ignorée (`{emoji}`) : {exc}")
        return warnings

    async def _prepare_rendered(
        self,
        raw_data: dict[str, Any],
        *,
        guild: discord.Guild | None,
        preview: bool = False,
    ) -> RenderedPayload:
        data_for_render = raw_data
        if isinstance(raw_data.get("live"), dict) or has_live_tokens(raw_data):
            data_for_render, _ = await resolve_live_variables(
                raw_data,
                guild=guild,
                allowed_services=self.bot.config.allowed_monitored_services,
            )
        return render_payload(data_for_render, preview=preview)

    async def _publish_to_channel(
        self,
        channel: discord.abc.Messageable,
        raw_data: dict[str, Any],
        *,
        file_blobs: list[tuple[str, bytes]],
        created_by: int | None,
    ) -> tuple[discord.Message, list[str]]:
        guild = getattr(channel, "guild", None)
        rendered = await self._prepare_rendered(raw_data, guild=guild, preview=False)
        files = _to_discord_files(file_blobs)
        warnings: list[str] = []
        webhook_id: int | None = None

        if rendered.webhook is not None:
            if not isinstance(channel, discord.abc.GuildChannel):
                raise EmbedValidationError("L'envoi via webhook nécessite un salon de serveur.")
            webhook = await self._get_or_create_webhook(channel)
            webhook_id = webhook.id
            send_kwargs: dict[str, Any] = {
                "wait": True,
                "allowed_mentions": rendered.allowed_mentions,
                "silent": rendered.silent,
            }
            if rendered.webhook.get("name"):
                send_kwargs["username"] = rendered.webhook["name"]
            if rendered.webhook.get("avatar_url"):
                send_kwargs["avatar_url"] = rendered.webhook["avatar_url"]
            if isinstance(channel, discord.Thread):
                send_kwargs["thread"] = channel
            if files:
                send_kwargs["files"] = files

            if rendered.mode == "v2":
                send_kwargs["view"] = rendered.view
            else:
                if rendered.content is not None:
                    send_kwargs["content"] = rendered.content
                if rendered.embeds:
                    send_kwargs["embeds"] = rendered.embeds
                if rendered.view is not None:
                    send_kwargs["view"] = rendered.view

            message: discord.Message = await webhook.send(**send_kwargs)
        else:
            send_kwargs = {
                "allowed_mentions": rendered.allowed_mentions,
                "silent": rendered.silent,
            }
            if files:
                send_kwargs["files"] = files

            if rendered.mode == "v2":
                send_kwargs["view"] = rendered.view
            else:
                if rendered.content is not None:
                    send_kwargs["content"] = rendered.content
                if rendered.embeds:
                    send_kwargs["embeds"] = rendered.embeds
                if rendered.poll is not None:
                    send_kwargs["poll"] = rendered.poll
                if rendered.view is not None:
                    send_kwargs["view"] = rendered.view

            message = await channel.send(**send_kwargs)

        if rendered.reactions:
            warnings.extend(await self._add_reactions_safe(message, rendered.reactions))

        guild_id = guild.id if guild else (self.bot.config.guild_id)
        channel_id = getattr(channel, "id", message.channel.id)

        await self.bot.db.upsert_interactive_message(
            message_id=message.id,
            guild_id=guild_id,
            channel_id=channel_id,
            webhook_id=webhook_id,
            mode=rendered.mode,
            raw_json=raw_data,
            components_json=rendered.components_map,
            created_by=created_by,
        )

        if rendered.live is not None:
            interval = int(rendered.live.get("interval_seconds", 120))
            await self.bot.db.upsert_live_embed(
                message_id=message.id,
                guild_id=guild_id,
                channel_id=channel_id,
                webhook_id=webhook_id,
                raw_json=raw_data,
                interval_seconds=interval,
                last_updated_at=int(time.time()),
                created_by=created_by,
            )

        return message, warnings

    async def _edit_existing_message(
        self,
        channel: discord.abc.GuildChannel,
        existing_msg: discord.Message,
        raw_data: dict[str, Any],
        *,
        file_blobs: list[tuple[str, bytes]],
        edited_by: int | None,
    ) -> discord.Message:
        guild = existing_msg.guild or self.bot.get_guild(self.bot.config.guild_id)
        rendered = await self._prepare_rendered(raw_data, guild=guild, preview=False)

        record = await self.bot.db.get_interactive_message(existing_msg.id)
        webhook_id: int | None = record["webhook_id"] if record else existing_msg.webhook_id

        attachments_arg: list[discord.Attachment | discord.File] | None = None
        if file_blobs:
            new_names = {name for name, _ in file_blobs}
            kept = [att for att in existing_msg.attachments if att.filename not in new_names]
            attachments_arg = [*kept, *_to_discord_files(file_blobs)]

        edit_kwargs: dict[str, Any] = {
            "allowed_mentions": rendered.allowed_mentions,
        }
        if attachments_arg is not None:
            edit_kwargs["attachments"] = attachments_arg

        if rendered.mode == "v2":
            edit_kwargs["view"] = rendered.view
        else:
            edit_kwargs["content"] = rendered.content
            edit_kwargs["embeds"] = rendered.embeds
            edit_kwargs["view"] = rendered.view

        edited_msg: discord.Message | None = None
        if webhook_id:
            try:
                base_channel = channel.parent if isinstance(channel, discord.Thread) else channel
                if hasattr(base_channel, "webhooks"):
                    webhooks = await base_channel.webhooks()  # type: ignore[union-attr]
                    for wh in webhooks:
                        if wh.id == webhook_id and wh.user and self.bot.user and wh.user.id == self.bot.user.id:
                            wh_kwargs = dict(edit_kwargs)
                            if isinstance(channel, discord.Thread):
                                wh_kwargs["thread"] = channel
                            edited_msg = await wh.edit_message(existing_msg.id, **wh_kwargs)
                            break
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Échec édition via webhook %s : %s", webhook_id, exc)
                webhook_id = None

        if edited_msg is None:
            edited_msg = await existing_msg.edit(**edit_kwargs)

        guild_id = guild.id if guild else self.bot.config.guild_id
        await self.bot.db.upsert_interactive_message(
            message_id=existing_msg.id,
            guild_id=guild_id,
            channel_id=channel.id,
            webhook_id=webhook_id,
            mode=rendered.mode,
            raw_json=raw_data,
            components_json=rendered.components_map,
            created_by=edited_by,
        )

        if rendered.live is not None:
            interval = int(rendered.live.get("interval_seconds", 120))
            await self.bot.db.upsert_live_embed(
                message_id=existing_msg.id,
                guild_id=guild_id,
                channel_id=channel.id,
                webhook_id=webhook_id,
                raw_json=raw_data,
                interval_seconds=interval,
                last_updated_at=int(time.time()),
                created_by=edited_by,
            )
        else:
            await self.bot.db.delete_live_embed(existing_msg.id)

        return edited_msg

    # ------------------------------------------------------------------
    # Background loops: Live Embeds (60s) & Scheduled Embeds (30s)
    # ------------------------------------------------------------------

    @tasks.loop(seconds=60)
    async def live_update_loop(self) -> None:
        rows = await self.bot.db.get_all_live_embeds()
        if not rows:
            return

        now = int(time.time())
        for row in rows:
            interval = max(30, int(row.get("interval_seconds") or 120))
            last_updated = int(row.get("last_updated_at") or 0)
            if now - last_updated < interval:
                continue

            msg_id = int(row["message_id"])
            channel_id = int(row["channel_id"])
            guild_id = int(row["guild_id"])
            webhook_id = row.get("webhook_id")

            try:
                raw_data = json.loads(row["raw_json"])
            except json.JSONDecodeError:
                logger.error("JSON live corrompu pour message %s — suppression.", msg_id)
                await self.bot.db.delete_live_embed(msg_id)
                continue

            guild = self.bot.get_guild(guild_id)
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except discord.NotFound:
                    logger.info("Salon %s introuvable — nettoyage live embed %s.", channel_id, msg_id)
                    await self.bot.db.delete_live_embed(msg_id)
                    await self.bot.db.delete_interactive_message(msg_id)
                    continue
                except (discord.Forbidden, discord.HTTPException):
                    continue

            if not isinstance(channel, discord.abc.GuildChannel):
                continue

            try:
                rendered = await self._prepare_rendered(raw_data, guild=guild, preview=False)
                edit_kwargs: dict[str, Any] = {
                    "allowed_mentions": rendered.allowed_mentions,
                }
                if rendered.mode == "v2":
                    edit_kwargs["view"] = rendered.view
                else:
                    edit_kwargs["content"] = rendered.content
                    edit_kwargs["embeds"] = rendered.embeds
                    edit_kwargs["view"] = rendered.view

                updated = False
                if webhook_id:
                    base_ch = channel.parent if isinstance(channel, discord.Thread) else channel
                    if hasattr(base_ch, "webhooks"):
                        webhooks = await base_ch.webhooks()  # type: ignore[union-attr]
                        for wh in webhooks:
                            if wh.id == webhook_id and wh.user and self.bot.user and wh.user.id == self.bot.user.id:
                                wh_kwargs = dict(edit_kwargs)
                                if isinstance(channel, discord.Thread):
                                    wh_kwargs["thread"] = channel
                                await wh.edit_message(msg_id, **wh_kwargs)
                                updated = True
                                break

                if not updated and isinstance(channel, discord.abc.Messageable):
                    msg = await channel.fetch_message(msg_id)
                    await msg.edit(**edit_kwargs)

                await self.bot.db.touch_live_embed(msg_id, now)
            except discord.NotFound:
                logger.info("Message live %s supprimé sur Discord — nettoyage BDD.", msg_id)
                await self.bot.db.delete_live_embed(msg_id)
                await self.bot.db.delete_interactive_message(msg_id)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Échec mise à jour live %s : %s", msg_id, exc)
            except Exception:
                logger.exception("Erreur inattendue dans live_update_loop pour %s", msg_id)

    @live_update_loop.before_loop
    async def before_live_update_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=30)
    async def scheduled_embeds_loop(self) -> None:
        due = await self.bot.db.get_due_scheduled_embeds()
        if not due:
            return

        for entry in due:
            sched_id = int(entry["id"])
            channel_id = int(entry["channel_id"])
            created_by = int(entry["created_by"])

            try:
                raw_data = json.loads(entry["json_data"])
                validate_or_raise(raw_data, available_attachments=None)
            except Exception as exc:
                logger.error("Envoi programmé #%s invalide : %s", sched_id, exc)
                await self.bot.db.delete_scheduled_embed(sched_id)
                continue

            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                    logger.warning("Salon %s inaccessible pour envoi programmé #%s : %s", channel_id, sched_id, exc)
                    await self.bot.db.delete_scheduled_embed(sched_id)
                    continue

            if not isinstance(channel, discord.abc.Messageable):
                await self.bot.db.delete_scheduled_embed(sched_id)
                continue

            try:
                await self._publish_to_channel(
                    channel,
                    raw_data,
                    file_blobs=[],
                    created_by=created_by,
                )
            except Exception as exc:
                logger.error("Échec publication programmée #%s : %s", sched_id, exc)
            finally:
                await self.bot.db.delete_scheduled_embed(sched_id)

    @scheduled_embeds_loop.before_loop
    async def before_scheduled_embeds_loop(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------
    # Autocomplete for saved templates
    # ------------------------------------------------------------------

    async def _template_name_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        templates = await self.bot.db.list_embed_templates()
        query = current.strip().lower()
        matches = [
            app_commands.Choice(name=t["name"], value=t["name"])
            for t in templates
            if not query or query in t["name"].lower()
        ]
        return matches[:25]

    # ------------------------------------------------------------------
    # Slash Commands (/embed ...)
    # ------------------------------------------------------------------

    @embed_group.command(name="preview", description="Valide et affiche un aperçu éphémère exact du JSON")
    @admin_only_check()
    @app_commands.describe(
        fichier_json="Fichier .json conforme au schéma du moteur",
        file1="Pièce jointe optionnelle #1 (référençable via attachment://nom)",
        file2="Pièce jointe optionnelle #2",
        file3="Pièce jointe optionnelle #3",
        file4="Pièce jointe optionnelle #4",
    )
    async def cmd_preview(
        self,
        interaction: discord.Interaction,
        fichier_json: discord.Attachment,
        file1: discord.Attachment | None = None,
        file2: discord.Attachment | None = None,
        file3: discord.Attachment | None = None,
        file4: discord.Attachment | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            raw_data = await _read_json_attachment(fichier_json)
            file_blobs = await _read_extra_files([file1, file2, file3, file4])
            validate_or_raise(
                raw_data,
                available_attachments={name for name, _ in file_blobs},
            )
            rendered = await self._prepare_rendered(raw_data, guild=interaction.guild, preview=True)
        except EmbedValidationError as exc:
            await interaction.followup.send(
                f"❌ **Validation échouée :**\n{exc.format_discord()}",
                ephemeral=True,
            )
            return

        files = _to_discord_files(file_blobs)
        notes: list[str] = []
        if rendered.webhook:
            notes.append(f"Webhook configuré : `{rendered.webhook.get('name') or 'Watcher Embeds'}`")
        if rendered.reactions:
            notes.append("Réactions auto : " + " ".join(rendered.reactions))
        if rendered.live:
            notes.append(f"Mode Live actif (toutes les {rendered.live.get('interval_seconds', 120)}s)")

        kwargs: dict[str, Any] = {
            "ephemeral": True,
            "allowed_mentions": rendered.allowed_mentions,
        }
        if files:
            kwargs["files"] = files

        if rendered.mode == "v2":
            kwargs["view"] = rendered.view
        else:
            preview_embeds = list(rendered.embeds)
            if rendered.poll_spec is not None and len(preview_embeds) < 10:
                preview_embeds.append(build_poll_preview_embed(rendered.poll_spec))
            elif rendered.poll_spec is not None:
                notes.append("Sondage natif présent (non prévisualisable au-delà de 10 embeds).")

            content_parts = [rendered.content] if rendered.content else []
            if notes:
                content_parts.append("-# 👁️ Aperçu — " + " · ".join(notes))
            if content_parts:
                kwargs["content"] = truncate("\n".join(content_parts), 2000)
            if preview_embeds:
                kwargs["embeds"] = preview_embeds
            if rendered.view is not None:
                kwargs["view"] = rendered.view

        try:
            await interaction.followup.send(**kwargs)
            if rendered.mode == "v2" and notes:
                await interaction.followup.send(
                    "-# 👁️ Aperçu V2 — " + " · ".join(notes),
                    ephemeral=True,
                )
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"❌ Discord a refusé l'aperçu : `{exc.text or exc}`",
                ephemeral=True,
            )

    @embed_group.command(name="send", description="Valide et publie un message JSON dans un salon")
    @admin_only_check()
    @app_commands.describe(
        channel="Salon cible de publication",
        fichier_json="Fichier .json conforme au schéma",
        file1="Pièce jointe optionnelle #1",
        file2="Pièce jointe optionnelle #2",
        file3="Pièce jointe optionnelle #3",
        file4="Pièce jointe optionnelle #4",
    )
    async def cmd_send(
        self,
        interaction: discord.Interaction,
        channel: TargetChannel,
        fichier_json: discord.Attachment,
        file1: discord.Attachment | None = None,
        file2: discord.Attachment | None = None,
        file3: discord.Attachment | None = None,
        file4: discord.Attachment | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            raw_data = await _read_json_attachment(fichier_json)
            file_blobs = await _read_extra_files([file1, file2, file3, file4])
            validate_or_raise(
                raw_data,
                available_attachments={name for name, _ in file_blobs},
            )
            msg, warnings = await self._publish_to_channel(
                channel,
                raw_data,
                file_blobs=file_blobs,
                created_by=interaction.user.id,
            )
        except EmbedValidationError as exc:
            await interaction.followup.send(
                f"❌ **Validation échouée :**\n{exc.format_discord()}",
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ Permission insuffisante pour publier dans {channel.mention}.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"❌ Erreur Discord lors de la publication : `{exc.text or exc}`",
                ephemeral=True,
            )
            return

        reply = f"✅ Message publié dans {channel.mention} : {msg.jump_url} (`{msg.id}`)"
        if warnings:
            reply += "\n⚠️ " + "\n⚠️ ".join(warnings[:5])
        await interaction.followup.send(reply, ephemeral=True)

    @embed_group.command(name="edit", description="Met à jour un message existant sans changer son ID")
    @admin_only_check()
    @app_commands.describe(
        channel="Salon contenant le message",
        message_id="ID du message à modifier",
        fichier_json="Nouveau fichier .json",
        file1="Pièce jointe optionnelle #1",
        file2="Pièce jointe optionnelle #2",
        file3="Pièce jointe optionnelle #3",
        file4="Pièce jointe optionnelle #4",
    )
    async def cmd_edit(
        self,
        interaction: discord.Interaction,
        channel: TargetChannel,
        message_id: str,
        fichier_json: discord.Attachment,
        file1: discord.Attachment | None = None,
        file2: discord.Attachment | None = None,
        file3: discord.Attachment | None = None,
        file4: discord.Attachment | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            msg_id = _parse_snowflake(message_id)
            existing_msg = await channel.fetch_message(msg_id)
            raw_data = await _read_json_attachment(fichier_json)
            file_blobs = await _read_extra_files([file1, file2, file3, file4])
            available = {att.filename for att in existing_msg.attachments} | {
                name for name, _ in file_blobs
            }
            validate_or_raise(raw_data, available_attachments=available)
            edited = await self._edit_existing_message(
                channel,
                existing_msg,
                raw_data,
                file_blobs=file_blobs,
                edited_by=interaction.user.id,
            )
        except EmbedValidationError as exc:
            await interaction.followup.send(
                f"❌ **Validation échouée :**\n{exc.format_discord()}",
                ephemeral=True,
            )
            return
        except discord.NotFound:
            await interaction.followup.send(
                "❌ Message introuvable dans ce salon.",
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ Permission insuffisante pour modifier ce message.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"❌ Erreur Discord lors de l'édition : `{exc.text or exc}`",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"✅ Message mis à jour : {edited.jump_url} (`{edited.id}`)",
            ephemeral=True,
        )

    @embed_group.command(name="clone", description="Duplique un message existant et sa configuration vers un autre salon")
    @admin_only_check()
    @app_commands.describe(
        source_channel="Salon source",
        message_id="ID du message à cloner",
        target_channel="Salon de destination",
    )
    async def cmd_clone(
        self,
        interaction: discord.Interaction,
        source_channel: TargetChannel,
        message_id: str,
        target_channel: TargetChannel,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            msg_id = _parse_snowflake(message_id)
            source_msg = await source_channel.fetch_message(msg_id)
        except EmbedValidationError as exc:
            await interaction.followup.send(f"❌ {exc.format_discord()}", ephemeral=True)
            return
        except discord.NotFound:
            await interaction.followup.send("❌ Message source introuvable.", ephemeral=True)
            return
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(f"❌ Impossible de lire le message source : `{exc}`", ephemeral=True)
            return

        record = await self.bot.db.get_interactive_message(msg_id)
        if record is not None:
            raw_data = json.loads(record["raw_json"])
        else:
            raw_data = reconstruct_json_from_message(source_msg)

        # Preserve any attachment:// files from source message
        file_blobs: list[tuple[str, bytes]] = []
        for att in source_msg.attachments[:4]:
            if att.size <= MAX_ATTACHMENT_BYTES:
                try:
                    file_blobs.append((att.filename, await att.read()))
                except discord.HTTPException:
                    pass

        try:
            validate_or_raise(raw_data, available_attachments={n for n, _ in file_blobs} if file_blobs else None)
            cloned, warnings = await self._publish_to_channel(
                target_channel,
                raw_data,
                file_blobs=file_blobs,
                created_by=interaction.user.id,
            )
        except EmbedValidationError as exc:
            await interaction.followup.send(
                f"❌ **Validation échouée lors du clonage :**\n{exc.format_discord()}",
                ephemeral=True,
            )
            return
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(
                f"❌ Erreur lors de la publication du clone : `{exc}`",
                ephemeral=True,
            )
            return

        reply = f"✅ Message cloné vers {target_channel.mention} : {cloned.jump_url} (`{cloned.id}`)"
        if warnings:
            reply += "\n⚠️ " + "\n⚠️ ".join(warnings[:5])
        await interaction.followup.send(reply, ephemeral=True)

    @embed_group.command(name="export", description="Exporte la configuration JSON complète d'un message")
    @admin_only_check()
    @app_commands.describe(
        channel="Salon du message",
        message_id="ID du message à exporter",
    )
    async def cmd_export(
        self,
        interaction: discord.Interaction,
        channel: TargetChannel,
        message_id: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            msg_id = _parse_snowflake(message_id)
        except EmbedValidationError as exc:
            await interaction.followup.send(f"❌ {exc.format_discord()}", ephemeral=True)
            return

        record = await self.bot.db.get_interactive_message(msg_id)
        source_note = "BDD interne"
        if record is not None:
            raw_data = json.loads(record["raw_json"])
        else:
            try:
                msg = await channel.fetch_message(msg_id)
            except discord.NotFound:
                await interaction.followup.send("❌ Message introuvable.", ephemeral=True)
                return
            except (discord.Forbidden, discord.HTTPException) as exc:
                await interaction.followup.send(f"❌ Impossible de lire ce message : `{exc}`", ephemeral=True)
                return
            raw_data = reconstruct_json_from_message(msg)
            source_note = "reconstruction depuis Discord"

        formatted = json.dumps(raw_data, indent=2, ensure_ascii=False)
        file = discord.File(
            io.BytesIO(formatted.encode("utf-8")),
            filename=f"embed_{msg_id}.json",
        )
        await interaction.followup.send(
            f"📤 Export JSON du message `{msg_id}` (source : {source_note}).",
            file=file,
            ephemeral=True,
        )

    @embed_group.command(name="stoplive", description="Stoppe la mise à jour automatique d'un message live")
    @admin_only_check()
    @app_commands.describe(message_id="ID du message live à arrêter")
    async def cmd_stoplive(
        self,
        interaction: discord.Interaction,
        message_id: str,
    ) -> None:
        try:
            msg_id = _parse_snowflake(message_id)
        except EmbedValidationError as exc:
            await interaction.response.send_message(f"❌ {exc.format_discord()}", ephemeral=True)
            return

        removed = await self.bot.db.delete_live_embed(msg_id)
        if removed:
            await interaction.response.send_message(
                f"⏹️ Mise à jour automatique arrêtée pour le message `{msg_id}` (le message Discord reste intact).",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"ℹ️ Aucun suivi live actif trouvé pour le message `{msg_id}`.",
                ephemeral=True,
            )

    @embed_group.command(name="save", description="Sauvegarde ou met à jour un template JSON en base")
    @admin_only_check()
    @app_commands.describe(
        nom="Nom court du template (ex: reglement, accueil)",
        fichier_json="Fichier .json à sauvegarder",
    )
    async def cmd_save(
        self,
        interaction: discord.Interaction,
        nom: str,
        fichier_json: discord.Attachment,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        clean_name = nom.strip().lower()
        if not clean_name or len(clean_name) > 64 or " " in clean_name:
            await interaction.followup.send(
                "❌ Le nom du template doit faire 1 à 64 caractères sans espaces.",
                ephemeral=True,
            )
            return

        try:
            raw_data = await _read_json_attachment(fichier_json)
            validate_or_raise(raw_data, available_attachments=None)
        except EmbedValidationError as exc:
            await interaction.followup.send(
                f"❌ **Validation échouée :**\n{exc.format_discord()}",
                ephemeral=True,
            )
            return

        saved_name = await self.bot.db.upsert_embed_template(
            clean_name,
            raw_data,
            interaction.user.id,
        )
        await interaction.followup.send(
            f"💾 Template `{saved_name}` sauvegardé (mode `{raw_data.get('mode', 'classic')}`).",
            ephemeral=True,
        )

    @embed_group.command(name="list", description="Liste les templates sauvegardés et les envois programmés")
    @admin_only_check()
    async def cmd_list(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        templates = await self.bot.db.list_embed_templates()
        scheduled = await self.bot.db.list_scheduled_embeds()

        embed = discord.Embed(
            title="📚 Bibliothèque & Planification d'Embeds",
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )

        if templates:
            tpl_lines: list[str] = []
            for t in templates[:25]:
                try:
                    mode = json.loads(t["json_data"]).get("mode", "classic")
                except json.JSONDecodeError:
                    mode = "?"
                tpl_lines.append(
                    f"• **`{t['name']}`** (`{mode}`) — maj {format_ts(t['updated_at'], 'R')}"
                )
            embed.add_field(
                name=f"Templates sauvegardés ({len(templates)})",
                value=truncate("\n".join(tpl_lines), 1000),
                inline=False,
            )
        else:
            embed.add_field(
                name="Templates sauvegardés (0)",
                value="*Aucun template enregistré. Utilisez `/embed save`.*",
                inline=False,
            )

        if scheduled:
            sch_lines: list[str] = []
            for s in scheduled[:20]:
                sch_lines.append(
                    f"• **`#{s['id']}`** → <#{s['channel_id']}> — {format_ts(s['send_at'], 'F')} ({format_ts(s['send_at'], 'R')})"
                )
            embed.add_field(
                name=f"Envois programmés en attente ({len(scheduled)})",
                value=truncate("\n".join(sch_lines), 1000),
                inline=False,
            )
        else:
            embed.add_field(
                name="Envois programmés (0)",
                value="*Aucun envoi programmé en attente.*",
                inline=False,
            )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @embed_group.command(name="send_template", description="Publie un template sauvegardé dans un salon")
    @admin_only_check()
    @app_commands.autocomplete(nom=_template_name_autocomplete)
    @app_commands.describe(
        nom="Nom du template sauvegardé",
        channel="Salon cible",
    )
    async def cmd_send_template(
        self,
        interaction: discord.Interaction,
        nom: str,
        channel: TargetChannel,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        tpl = await self.bot.db.get_embed_template(nom)
        if tpl is None:
            await interaction.followup.send(
                f"❌ Template `{nom}` introuvable.",
                ephemeral=True,
            )
            return

        try:
            raw_data = json.loads(tpl["json_data"])
            validate_or_raise(raw_data, available_attachments=None)
            msg, warnings = await self._publish_to_channel(
                channel,
                raw_data,
                file_blobs=[],
                created_by=interaction.user.id,
            )
        except EmbedValidationError as exc:
            await interaction.followup.send(
                f"❌ **Validation échouée :**\n{exc.format_discord()}",
                ephemeral=True,
            )
            return
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(
                f"❌ Erreur lors de la publication du template : `{exc}`",
                ephemeral=True,
            )
            return

        reply = f"✅ Template `{tpl['name']}` publié dans {channel.mention} : {msg.jump_url}"
        if warnings:
            reply += "\n⚠️ " + "\n⚠️ ".join(warnings[:5])
        await interaction.followup.send(reply, ephemeral=True)

    @embed_group.command(name="delete_template", description="Supprime un template de la base")
    @admin_only_check()
    @app_commands.autocomplete(nom=_template_name_autocomplete)
    @app_commands.describe(nom="Nom du template à supprimer")
    async def cmd_delete_template(
        self,
        interaction: discord.Interaction,
        nom: str,
    ) -> None:
        deleted = await self.bot.db.delete_embed_template(nom)
        if deleted:
            await interaction.response.send_message(
                f"🗑️ Template `{nom.strip().lower()}` supprimé.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"❌ Template `{nom}` introuvable.",
                ephemeral=True,
            )

    @embed_group.command(name="schedule", description="Programme l'envoi automatique d'un JSON (heure de Paris)")
    @admin_only_check()
    @app_commands.describe(
        channel="Salon cible",
        date_heure="Date et heure au format YYYY-MM-DD HH:MM (fuseau Europe/Paris)",
        fichier_json="Fichier .json à programmer",
    )
    async def cmd_schedule(
        self,
        interaction: discord.Interaction,
        channel: TargetChannel,
        date_heure: str,
        fichier_json: discord.Attachment,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            naive_dt = datetime.strptime(date_heure.strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            await interaction.followup.send(
                "❌ Format de date invalide. Format attendu : `YYYY-MM-DD HH:MM` (ex: `2026-12-25 18:30`, heure de Paris).",
                ephemeral=True,
            )
            return

        paris_dt = naive_dt.replace(tzinfo=_paris_tz())
        send_at = int(paris_dt.astimezone(timezone.utc).timestamp())
        if send_at <= int(time.time()):
            await interaction.followup.send(
                "❌ La date/heure programmée doit être située dans le futur (fuseau `Europe/Paris`).",
                ephemeral=True,
            )
            return

        try:
            raw_data = await _read_json_attachment(fichier_json)
            validate_or_raise(raw_data, available_attachments=None)
        except EmbedValidationError as exc:
            await interaction.followup.send(
                f"❌ **Validation échouée :**\n{exc.format_discord()}",
                ephemeral=True,
            )
            return

        sched_id = await self.bot.db.add_scheduled_embed(
            channel.id,
            raw_data,
            send_at,
            interaction.user.id,
        )
        await interaction.followup.send(
            f"⏰ Envoi programmé **#{sched_id}** dans {channel.mention} pour le {format_ts(send_at, 'F')} ({format_ts(send_at, 'R')}).",
            ephemeral=True,
        )

    @embed_group.command(name="prompt", description="Génère et envoie la spécification IA autonome embed_ai_spec.md")
    @admin_only_check()
    async def cmd_prompt(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id or self.bot.config.guild_id
        spec_md = generate_ai_spec_markdown(
            guild_id=guild_id,
            allowed_services=self.bot.config.allowed_monitored_services,
        )
        file = discord.File(
            io.BytesIO(spec_md.encode("utf-8")),
            filename="embed_ai_spec.md",
        )
        await interaction.response.send_message(
            "📄 Voici `embed_ai_spec.md` : joignez ce fichier directement à votre conversation IA puis formulez votre demande dans le chat.",
            file=file,
            ephemeral=True,
        )


async def setup(bot: WatcherBot) -> None:
    await bot.add_cog(EmbedsCog(bot))
