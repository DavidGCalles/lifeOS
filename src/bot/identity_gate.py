"""Puerta de identidad del edge — v3-FR-11a (#187).

Puente entre Telegram y el IdentityRegistry (identity.py): el registro no
sabe nada de Telegram, y este módulo no decide gobernanza, solo traduce.

Responsabilidades:
- Desconocido que escribe 1:1 → alta PENDING (enroll) + aviso. El slug sale
  del username de Telegram si pasa el contrato del substrato; si no, fallback
  determinista user_<telegram_id>.
- PENDING que insiste → aviso de que sigue pendiente (no se despacha a Jane:
  sin entidad resuelta no hay identidad que despachar).
- ADMIN → comandos de gobernanza: /pendientes (catálogo de altas) y
  /autorizar <telegram_id> (nace la entidad con origin=runtime). Cualquier
  otro mensaje de un ADMIN vuelve a Jane (None).

Ninguna excepción sale de aquí: IdentityError y SubstrateError se traducen
en aviso al usuario (lección del 02a: el loop no muere por un update).
"""
import logging

from .identity import (
    IdentityError, IdentityRegistry, STATUS_PENDING, SLUG_PATTERN,
)
from .mcp import SubstrateError

log = logging.getLogger("edge-bot.identity_gate")

CMD_PENDING = "/pendientes"
CMD_AUTHORIZAR = "/autorizar"


def slug_para(username: str | None, telegram_id: int) -> str:
    """Slug del alta: el username de Telegram si pasa el contrato del
    substrato ([a-z0-9_-], máx 64, en minúsculas); si no, fallback
    determinista y único por telegram_id."""
    candidate = (username or "").strip().lstrip("@").lower()
    if SLUG_PATTERN.fullmatch(candidate):
        return candidate
    return f"user_{telegram_id}"


def label_de(sender: dict) -> str | None:
    """Label legible del alta: nombre completo de Telegram, si lo hay."""
    parts = [sender.get("first_name"), sender.get("last_name")]
    name = " ".join(p for p in parts if p).strip()
    return name or None


def actor_para(sender: dict) -> str:
    """Identifica al hablante para el actor del dispatch.

    El username va con @ para no confundirlo con el slug de entidad; sin
    username se usa el telegram_id, estable aunque cambie el nombre.
    """
    username = (sender.get("username") or "").strip()
    if username:
        return ("@" + username.lstrip("@"))[:128]
    telegram_id = sender.get("id")
    return f"telegram_{telegram_id}" if telegram_id is not None else "desconocido"


def dispatch_context(registry: IdentityRegistry, sender: dict) -> dict[str, str] | None:
    """Contexto de dispatch para un ADMIN resuelto; None si no hay entidad.

    La entity viaja como slug del registro y coreAI la resuelve a entity_id;
    el actor identifica al hablante. Ninguno viaja dentro de task_payload.
    """
    telegram_id = sender.get("id")
    if telegram_id is None:
        return None
    record = registry.resolve(int(telegram_id))
    if record is None or not record.is_admin:
        return None
    return {"entity": record.slug, "actor": actor_para(sender)}


def _es_comando(text: str, cmd: str) -> bool:
    return text == cmd or text.startswith(cmd + " ")


async def gate(registry: IdentityRegistry, sender: dict, text: str,
               task: str) -> str | None:
    """Traduce un mensaje 1:1 a la gobernanza de identidad.

    Devuelve el texto de respuesta si el mensaje lo atiende la puerta
    (alta, pendiente o comando de ADMIN), o None si debe continuar a Jane.
    """
    telegram_id = sender.get("id")
    if telegram_id is None:
        log.warning("task=%s sender sin id, puerta pasiva", task)
        return None
    telegram_id = int(telegram_id)
    record = registry.resolve(telegram_id)

    if record is None:
        # desconocido → alta PENDING local (nada viaja al substrato aquí)
        try:
            rec = registry.enroll(
                telegram_id,
                slug_para(sender.get("username"), telegram_id),
                label_de(sender),
            )
        except IdentityError as e:
            return str(e)
        log.info("task=%s alta PENDING telegram_id=%s slug=%r",
                 task, telegram_id, rec.slug)
        return (
            f"Te he registrado como alta pendiente ({rec.slug}). Un ADMIN "
            f"tiene que autorizarte desde {CMD_PENDING} + {CMD_AUTHORIZAR} "
            "para que tu identidad nazca en coreAI."
        )

    if record.status == STATUS_PENDING:
        return (
            f"Tu alta ({record.slug}) sigue pendiente: un ADMIN tiene que "
            "autorizarte antes de que tu identidad nazca."
        )

    # ADMIN: comandos de gobernanza; todo lo demás vuelve a Jane
    if _es_comando(text, CMD_PENDING):
        pendings = registry.pending()
        if not pendings:
            return "No hay altas pendientes."
        lineas = [
            f"- {p.telegram_id} → slug {p.slug}"
            + (f" ({p.label})" if p.label else "")
            for p in pendings
        ]
        return "Altas pendientes de autorización:\n" + "\n".join(lineas)

    if _es_comando(text, CMD_AUTHORIZAR):
        parts = text.split()
        if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
            return (
                f"Uso: {CMD_AUTHORIZAR} <telegram_id> (el id de la alta "
                f"pendiente que ves en {CMD_PENDING})."
            )
        try:
            rec = await registry.authorize(telegram_id, int(parts[1]), task=task)
        except (IdentityError, SubstrateError) as e:
            return str(e)
        return (
            f"Autorizada: {rec.slug} ya es ADMIN con entity_id "
            f"{rec.entity_id} (entidad nacida con origin=runtime en coreAI)."
        )

    return None
