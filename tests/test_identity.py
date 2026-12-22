"""Tests herméticos del registro de identidad — v3-FR-11a (#187).

El objeto bajo test es el REGISTRO LOCAL y su traducción al contrato
coreai_register_entity (ADR-012-A-002 del substrato), NO el transporte:
el cliente MCP va mockeado (AsyncMock), sin red y sin coreAI corriendo.
El contrato contra el que se traduce es público en su superficie
(RegisterEntityRequest extra=forbid: entity/slug/label; respuesta con
entity_id, slug, origin, can_register, created_at).

Estos tests son el canario del flujo de alta: si el substrato cambia su
contrato (o el registro se descamina), el fallo salta aquí en lugar de
en un chat de Telegram con el alta esperando.
"""
import json
from unittest.mock import AsyncMock

import pytest

from src.bot.identity import (
    IdentityError, IdentityRegistry, STATUS_ADMIN, STATUS_PENDING,
)
from src.bot.mcp import SubstrateError

ADMIN_TG = 1000
ADMIN_SLUG = "david"
NEW_TG = 2000
NEW_SLUG = "gabi"


def _registered_response(slug=NEW_SLUG, origin="runtime"):
    return json.dumps({
        "entity_id": "3f2a1b0c-0000-4000-8000-00000000000a",
        "slug": slug, "label": None, "origin": origin,
        "can_register": False, "created_at": "2026-12-22T07:00:00Z",
    })


def _registry(client=None, path=None):
    client = client or AsyncMock()
    reg = IdentityRegistry(client, path=path)
    # bootstrap del ADMIN (raíz de confianza local, como el YAML en el
    # substrato): el primer ADMIN no puede nacer de una alta runtime
    reg._records[ADMIN_TG] = {
        "status": STATUS_ADMIN, "slug": ADMIN_SLUG,
        "label": None, "entity_id": "aaa-bbb",
    }
    return reg


# --- mapeo alta/baja ----------------------------------------------------

def test_desconocido_resuelve_none():
    reg = _registry()
    assert reg.resolve(NEW_TG) is None
    assert reg.is_admin(NEW_TG) is False


def test_alta_pending_y_mapeo():
    reg = _registry()
    rec = reg.enroll(NEW_TG, NEW_SLUG)
    assert rec.status == STATUS_PENDING
    assert rec.entity_id is None
    assert reg.pending() == [rec]


def test_baja_quita_el_mapeo_y_es_idempotente():
    reg = _registry()
    reg.enroll(NEW_TG, NEW_SLUG)
    assert reg.remove(NEW_TG) is True
    assert reg.resolve(NEW_TG) is None
    assert reg.remove(NEW_TG) is False


# --- estados PENDING→ADMIN vía coreai_register_entity --------------------

@pytest.mark.asyncio
async def test_authorize_nace_entidad_y_pasa_a_admin():
    client = AsyncMock()
    client.call.return_value = _registered_response()
    reg = _registry(client)
    reg.enroll(NEW_TG, NEW_SLUG)
    (await reg.authorize(ADMIN_TG, NEW_TG, task="t1"))

    rec = reg.resolve(NEW_TG)
    assert rec.status == STATUS_ADMIN
    assert rec.entity_id == "3f2a1b0c-0000-4000-8000-00000000000a"
    assert reg.is_admin(NEW_TG) is True
    assert reg.pending() == []


@pytest.mark.asyncio
async def test_authorize_traduce_al_contrato_extra_forbid():
    """RegisterEntityRequest es extra=forbid y la identidad del
    despachante viaja como argumento de tool (entity), no en payload:
    la traducción se construye clave a clave — exactamente estas."""
    client = AsyncMock()
    client.call.return_value = _registered_response()
    reg = _registry(client)
    reg.enroll(NEW_TG, NEW_SLUG, label="Gabi")

    await reg.authorize(ADMIN_TG, NEW_TG, task="t2")

    client.call.assert_awaited_once_with(
        "coreai_register_entity",
        {"entity": ADMIN_SLUG, "slug": NEW_SLUG, "label": "Gabi"},
        "t2",
    )


@pytest.mark.asyncio
async def test_authorize_sin_label_no_envia_la_clave():
    client = AsyncMock()
    client.call.return_value = _registered_response()
    reg = _registry(client)
    reg.enroll(NEW_TG, NEW_SLUG)

    await reg.authorize(ADMIN_TG, NEW_TG, task="t3")

    _name, args, _task = client.call.await_args.args
    assert set(args.keys()) == {"entity", "slug"}


@pytest.mark.asyncio
async def test_authorize_solo_por_admin_local():
    client = AsyncMock()
    reg = _registry(client)  # NEW_TG no es ADMIN
    reg.enroll(NEW_TG, NEW_SLUG)

    with pytest.raises(IdentityError, match="solo un ADMIN"):
        await reg.authorize(NEW_TG, NEW_TG, task="t4")
    client.call.assert_not_awaited()
    assert reg.resolve(NEW_TG).status == STATUS_PENDING


@pytest.mark.asyncio
async def test_authorize_de_objetivo_sin_alta_rebota():
    reg = _registry()

    with pytest.raises(IdentityError, match="Solo se autoriza una alta PENDING"):
        await reg.authorize(ADMIN_TG, NEW_TG, task="t5")


# --- colisión de slug: determinista, con catálogo inline -------------------

def test_colision_local_de_slug_es_fallo_determinista():
    reg = _registry()
    reg.enroll(NEW_TG, NEW_SLUG)

    with pytest.raises(IdentityError, match="ya está reclamado"):
        reg.enroll(3000, NEW_SLUG)
    # catálogo inline: la colisión se decide con la lista delante
    msg = "slugs reclamados"
    with pytest.raises(IdentityError) as e:
        reg.enroll(3000, NEW_SLUG)
    assert msg in e.value.args[0].lower()
    assert NEW_SLUG in e.value.args[0]


@pytest.mark.asyncio
async def test_colision_del_substrato_propaga_su_veneno_sin_cambiar_estado():
    """D9 del substrato: el slug ya existe en la tabla (YAML o runtime).
    El registro local NO cambia de estado — la alta no ocurrió."""
    client = AsyncMock()
    client.call.side_effect = SubstrateError(
        "core-mcp coreai_register_entity task=t6 respondió con error: "
        "El slug 'gabi' ya está registrado en este despliegue"
    )
    reg = _registry(client)
    reg.enroll(NEW_TG, NEW_SLUG)

    with pytest.raises(SubstrateError, match="ya está registrado"):
        await reg.authorize(ADMIN_TG, NEW_TG, task="t6")
    assert reg.resolve(NEW_TG).status == STATUS_PENDING


# --- respuestas del substrato: forma validada, nada silencioso -------------

@pytest.mark.asyncio
async def test_respuesta_malformada_es_error_de_substrato():
    client = AsyncMock()
    client.call.return_value = "esto no es JSON del substrato"
    reg = _registry(client)
    reg.enroll(NEW_TG, NEW_SLUG)

    with pytest.raises(SubstrateError, match="forma inesperada"):
        await reg.authorize(ADMIN_TG, NEW_TG, task="t7")


@pytest.mark.asyncio
async def test_origin_distinto_de_runtime_rebota():
    client = AsyncMock()
    client.call.return_value = _registered_response(origin="yaml")
    reg = _registry(client)
    reg.enroll(NEW_TG, NEW_SLUG)

    with pytest.raises(SubstrateError, match="origin"):
        await reg.authorize(ADMIN_TG, NEW_TG, task="t8")


@pytest.mark.asyncio
async def test_slug_de_vuelta_distinto_rebota():
    client = AsyncMock()
    client.call.return_value = _registered_response(slug="otro")
    reg = _registry(client)
    reg.enroll(NEW_TG, NEW_SLUG)

    with pytest.raises(SubstrateError, match="distinto del pedido"):
        await reg.authorize(ADMIN_TG, NEW_TG, task="t9")


# --- validación de forma antes de abrir canal -------------------------------

def test_slug_invalido_rebota_antes_de_todo():
    reg = _registry()
    with pytest.raises(IdentityError, match="charset"):
        reg.enroll(NEW_TG, "Gabi!")


def test_doble_alta_del_mismo_telegram_es_error():
    reg = _registry()
    reg.enroll(NEW_TG, NEW_SLUG)
    with pytest.raises(IdentityError, match="ya tiene una alta en curso"):
        reg.enroll(NEW_TG, "otro-slug")


def test_repetir_la_misma_alta_es_idempotente():
    reg = _registry()
    first = reg.enroll(NEW_TG, NEW_SLUG)
    second = reg.enroll(NEW_TG, NEW_SLUG)
    assert first == second
    assert len(reg.pending()) == 1


# --- persistencia JSON opcional ----------------------------------------------

def test_el_registro_persiste_y_recarga(tmp_path):
    path = str(tmp_path / "identity.json")
    reg = _registry(path=path)
    reg.enroll(NEW_TG, NEW_SLUG, label="Gabi")

    # otra instancia sobre el mismo fichero ve el mismo mapeo
    reg2 = _registry(path=path)
    rec = reg2.resolve(NEW_TG)
    assert rec.status == STATUS_PENDING
    assert rec.slug == NEW_SLUG
    assert rec.label == "Gabi"


def test_fichero_corrupto_arranca_vacio_no_mueve():
    import os
    path = "/tmp/lifeos-test-identity-corrupto.json"
    with open(path, "w", encoding="utf-8") as f:
        f.write("{no es json")
    reg = IdentityRegistry(path=path)
    assert reg.resolve(ADMIN_TG) is None
    os.remove(path)
