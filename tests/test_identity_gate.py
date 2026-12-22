"""Tests herméticos de la puerta de identidad — v3-FR-11a (#187).

El objeto bajo test es la traducción Telegram↔registro (identity_gate.py):
desconocido → PENDING, PENDING → aviso, ADMIN → /pendientes y /autorizar.
El cliente MCP va mockeado (AsyncMock): sin red y sin coreAI corriendo.
"""
import json
from unittest.mock import AsyncMock

import pytest

from src.bot.identity import IdentityError, IdentityRegistry, STATUS_ADMIN, STATUS_PENDING
from src.bot.identity_gate import (
    actor_para, dispatch_context, gate, label_de, slug_para,
)

ADMIN_TG = 1000
NEW_TG = 2000


def _registry(client=None):
    reg = IdentityRegistry(client or AsyncMock())
    reg.bootstrap_admin(ADMIN_TG, "david")
    return reg


def _sender(tg=NEW_TG, username="gabi", first="Gabi"):
    return {"id": tg, "username": username, "first_name": first}


def _registered_response(slug="gabi"):
    return json.dumps({
        "entity_id": "3f2a1b0c-0000-4000-8000-00000000000a",
        "slug": slug, "label": None, "origin": "runtime",
        "can_register": False, "created_at": "2026-12-22T07:00:00Z",
    })


# --- slug y label ---------------------------------------------------------

def test_slug_del_username_si_pasa_el_contrato():
    assert slug_para("Gabi", NEW_TG) == "gabi"
    assert slug_para("@gabi", NEW_TG) == "gabi"


def test_slug_fallback_sin_username_o_invalido():
    assert slug_para(None, NEW_TG) == f"user_{NEW_TG}"
    assert slug_para("no vale!", NEW_TG) == f"user_{NEW_TG}"


def test_label_del_nombre_completo():
    assert label_de({"first_name": "Gabi", "last_name": "López"}) == "Gabi López"
    assert label_de({"first_name": "Gabi"}) == "Gabi"
    assert label_de({}) is None


# --- desconocido → PENDING -------------------------------------------------

@pytest.mark.asyncio
async def test_desconocido_queda_pending_con_aviso():
    reg = _registry()
    reply = await gate(reg, _sender(), "hola", task="t1")
    rec = reg.resolve(NEW_TG)
    assert rec.status == STATUS_PENDING
    assert rec.slug == "gabi"
    assert rec.label == "Gabi"
    assert "pendiente" in reply
    # el alta local NO toca el substrato
    reg._client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_desconocido_sin_username_usa_fallback():
    reg = _registry()
    await gate(reg, _sender(username=None), "hola", task="t2")
    assert reg.resolve(NEW_TG).slug == f"user_{NEW_TG}"


@pytest.mark.asyncio
async def test_colision_de_slug_devuelve_error_y_no_registra():
    reg = _registry()
    await gate(reg, _sender(), "hola", task="t3")
    reply = await gate(reg, _sender(tg=3000), "hola", task="t4")
    assert "reclamado" in reply
    assert reg.resolve(3000) is None


# --- PENDING insiste --------------------------------------------------------

@pytest.mark.asyncio
async def test_pending_recibe_aviso_y_no_pasa_a_jane():
    reg = _registry()
    await gate(reg, _sender(), "hola", task="t5")
    reply = await gate(reg, _sender(), "otra cosa", task="t6")
    assert "pendiente" in reply
    assert reg.resolve(NEW_TG).status == STATUS_PENDING


# --- ADMIN: comandos --------------------------------------------------------

@pytest.mark.asyncio
async def test_admin_pendientes_vacio_y_con_altas():
    reg = _registry()
    reply = await gate(reg, {"id": ADMIN_TG}, "/pendientes", task="t7")
    assert "No hay altas pendientes" in reply
    await gate(reg, _sender(), "hola", task="t8")
    reply = await gate(reg, {"id": ADMIN_TG}, "/pendientes", task="t9")
    assert str(NEW_TG) in reply and "gabi" in reply


@pytest.mark.asyncio
async def test_autorizar_nace_entidad_con_origin_runtime():
    client = AsyncMock()
    client.call.return_value = _registered_response()
    reg = _registry(client)
    await gate(reg, _sender(), "hola", task="t10")
    reply = await gate(reg, {"id": ADMIN_TG}, f"/autorizar {NEW_TG}", task="t11")
    rec = reg.resolve(NEW_TG)
    assert rec.status == STATUS_ADMIN
    assert rec.entity_id is not None
    assert "origin=runtime" in reply
    client.call.assert_awaited_once_with(
        "coreai_register_entity",
        {"entity": "david", "slug": "gabi", "label": "Gabi"},
        "t11",
    )


@pytest.mark.asyncio
async def test_autorizar_uso_incorrecto():
    reg = _registry()
    reply = await gate(reg, {"id": ADMIN_TG}, "/autorizar", task="t12")
    assert "Uso: /autorizar" in reply


@pytest.mark.asyncio
async def test_autorizar_objetivo_inexistente_devuelve_error():
    reg = _registry()
    reply = await gate(reg, {"id": ADMIN_TG}, f"/autorizar {NEW_TG}", task="t13")
    assert "PENDING" in reply or "alta" in reply


@pytest.mark.asyncio
async def test_mensaje_normal_de_admin_vuelve_a_jane():
    reg = _registry()
    assert await gate(reg, {"id": ADMIN_TG}, "hola", task="t14") is None
    assert await gate(reg, {"id": ADMIN_TG}, "/comando-desconocido", task="t15") is None


# --- bootstrap del primer ADMIN ---------------------------------------------

def test_bootstrap_admin_idempotente_y_sin_sobreescribir():
    reg = _registry()
    rec = reg.bootstrap_admin(ADMIN_TG, "david")
    assert rec.status == STATUS_ADMIN


def test_bootstrap_admin_slug_reclamado_rebota():
    reg = _registry()
    with pytest.raises(IdentityError):
        reg.bootstrap_admin(9999, "david")


def test_bootstrap_admin_slug_invalido_rebota():
    reg = IdentityRegistry()
    with pytest.raises(IdentityError):
        reg.bootstrap_admin(ADMIN_TG, "No Vale!")


# --- contexto de dispatch entity+actor (#188) ----------------------------

def test_actor_identifica_al_hablante():
    assert actor_para(_sender(username="gabi")) == "@gabi"
    assert actor_para(_sender(username="@gabi")) == "@gabi"
    assert actor_para(_sender(username=None)) == f"telegram_{NEW_TG}"


def test_dispatch_context_solo_para_admin_resuelto():
    reg = _registry()
    ctx = dispatch_context(reg, {"id": ADMIN_TG, "username": "david"})
    assert ctx == {"entity": "david", "actor": "@david"}
    assert dispatch_context(reg, _sender()) is None
    reg.enroll(NEW_TG, "gabi")
    assert dispatch_context(reg, _sender()) is None
    assert dispatch_context(reg, {"username": "sin-id"}) is None
