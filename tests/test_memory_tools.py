"""Tests herméticos de la traducción de borde — v3-FR-02b (#169) + v3-FR-12a (#184) + v3-FR-12b (#183).

El objeto bajo test es la CAPA DE TRADUCCIÓN (persona → substrato), NO el
transporte: el cliente MCP va mockeado (AsyncMock), sin red y sin coreAI
corriendo. El contrato del substrato contra el que se traduce es público
en su propia superficie (coreai_dispatch_task / coreai_search_context,
contratos VECTORIZE_EVENT y RecallTextRequest extra=forbid).

Desde v3-FR-12a (#184) el recall 1:1 son DOS dispatches (owner = entidad
del hablante + owner = entidad familiar) con fusión dedupe por point_id:
estos tests fijan esa fusión y el owner por defecto.

Desde v3-FR-12b (#183) compartir a familia es un recall owner=familia
(idempotencia por match exacto) + un re-dispatch de la copia con el sobre
entity=familia: estos tests fijan esa traducción.

Estos tests son el canario del mapeo: si el substrato cambia su
contrato (o la traducción se descamina), el fallo salta aquí en lugar de
en un chat de Telegram con el patrón esperando.
"""
import json
from unittest.mock import AsyncMock

import pytest

from src.bot.memory_tools import EDGE_TOOLS, MemoryTools

DISPATCH = {"task_id": "7f1b2c3d-0000-4000-8000-000000000001",
            "session_id": "sess-1", "status": "PENDING"}


def _memory_tools(client=None, family="familia"):
    client = client or AsyncMock()
    return MemoryTools(client, project="lifeos", family_entity=family), client


def _call(name, arguments) -> dict:
    return {
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


# --- superficie de borde ------------------------------------------------

def test_superficie_exacta_tres_tools():
    """La persona ve EXACTAMENTE memory_save, memory_recall y memory_share:
    nada del catálogo del substrato (6 tools, admin de DLQ incluido) se
    filtra a la conversación."""
    names = {t["function"]["name"] for t in EDGE_TOOLS}
    assert names == {"memory_save", "memory_recall", "memory_share"}


def test_schemas_declaran_argumento_y_closed_properties():
    for tool in EDGE_TOOLS:
        schema = tool["function"]["parameters"]
        assert schema["additionalProperties"] is False
        assert len(schema["required"]) == 1


def test_recall_declara_memoria_propia_y_familiar():
    """La descripción que ve el modelo menciona ambas memorias: Jane debe
    saber que el recall ya viene fusionado (no hay que pedir dos cosas)."""
    recall = next(t for t in EDGE_TOOLS
                  if t["function"]["name"] == "memory_recall")
    desc = recall["function"]["description"]
    assert "propia" in desc and "familiar" in desc


def test_share_declara_compartir_a_familia():
    """La descripción de memory_share menciona la memoria familiar y pide
    el texto exacto del recuerdo: Jane comparte lo guardado, no un
    resumen improvisado."""
    share = next(t for t in EDGE_TOOLS
                 if t["function"]["name"] == "memory_share")
    desc = share["function"]["description"]
    assert "familia" in desc and "familiar" in desc
    assert "exacto" in desc


# --- memory_save → coreai_dispatch_task --------------------------------

@pytest.mark.asyncio
async def test_save_traduce_a_dispatch_vectorize_event():
    mt, client = _memory_tools()
    client.call.return_value = json.dumps(DISPATCH)

    ok, text = await mt.execute(
        _call("memory_save", {"texto": "El jueves hay que llamar a Natalia"}),
        task="t1", entity="david", actor="@david",
    )

    assert ok is True
    assert DISPATCH["task_id"] in text
    client.call.assert_awaited_once_with(
        "coreai_dispatch_task",
        {"task_type": "vectorize_event",
         "task_payload": {"content": "El jueves hay que llamar a Natalia",
                          "project": "lifeos"},
         "entity": "david", "actor": "@david"},
        "t1",
    )


@pytest.mark.asyncio
async def test_save_arg_extra_del_modelo_nunca_llega_al_substrato():
    """VECTORIZE_EVENT es extra=forbid: el modelo puede alucinar tantos
    argumentos como quiera — el payload al substrato sale SIEMPRE de dos
    claves. Esta es la guarda que acota el rango de error del LLM."""
    mt, client = _memory_tools()
    client.call.return_value = json.dumps(DISPATCH)

    ok, _ = await mt.execute(
        _call("memory_save", {"texto": "dato", "urgente": True,
                              "entity": "fake", "actor": "fake"}),
        task="t1", entity="david", actor="@david",
    )

    assert ok is True
    _name, args, _task = client.call.await_args.args
    assert set(args.keys()) == {"task_type", "task_payload", "entity", "actor"}
    assert set(args["task_payload"].keys()) == {"content", "project"}
    assert args["entity"] == "david"
    assert args["actor"] == "@david"
    assert "actor" not in args["task_payload"]


@pytest.mark.asyncio
async def test_save_texto_vacio_no_abre_canal():
    mt, client = _memory_tools()
    ok, text = await mt.execute(_call("memory_save", {"texto": "   "}), task="t1")
    assert ok is False
    client.call.assert_not_awaited()


# --- memory_recall → coreai_search_context ×2 (v3-FR-12a) ---------------

def _hit(content="El jueves hay que llamar a Natalia", score=0.92,
         owner=None, point_id="9c8b7a6d-0000-4000-8000-000000000002"):
    return {"point_id": point_id, "domain": "system", "score": score,
            "content": content, "session_id": None, "project": "lifeos",
            "owner": owner}


@pytest.mark.asyncio
async def test_recall_dos_dispatches_owner_propio_y_familiar():
    """v3-FR-12a: el recall 1:1 son DOS búsquedas — owner = entidad del
    hablante (memoria propia) y owner = entidad familiar (fusión), con el
    payload del contrato RecallTextRequest (extra=forbid, con owner)."""
    mt, client = _memory_tools()
    propio = json.dumps({"hits": [
        _hit(content="Mi número es 600111222", score=0.91,
             owner="david", point_id="p-1")]})
    familiar = json.dumps({"hits": [
        _hit(content="La boda de la prima es en mayo", score=0.88,
             owner="familia", point_id="p-2")]})
    client.call.side_effect = [propio, familiar]

    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "qué tengo apuntado"}),
        task="t2", entity="david",
    )

    assert ok is True
    assert "600111222" in text and "boda" in text
    assert client.call.await_count == 2
    first = client.call.await_args_list[0].args
    second = client.call.await_args_list[1].args
    assert first[0] == "coreai_search_context"
    assert second[0] == "coreai_search_context"
    assert first[1]["owner"] == "david"
    assert second[1]["owner"] == "familia"
    for _n, args, _t in (first, second):
        assert set(args.keys()) == {"query", "project", "owner", "top_k"}


@pytest.mark.asyncio
async def test_recall_dedupe_por_point_id():
    """Un mismo point_id devuelto por ambos owners se fusiona en UN
    registro: la fusión deduplica por id de punto (DoD del 12a)."""
    mt, client = _memory_tools()
    mismo = _hit(content="El mismo dato", score=0.9, point_id="p-x")
    client.call.side_effect = [
        json.dumps({"hits": [mismo]}),
        json.dumps({"hits": [dict(mismo)]}),
    ]

    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "x"}), task="t2", entity="david",
    )

    assert ok is True
    assert text.count("El mismo dato") == 1


@pytest.mark.asyncio
async def test_recall_fusion_global_ordenada_por_similitud():
    """El merge es global: un hit familiar con más similitud sale antes
    que uno propio con menos, sin importar el orden de los dispatches."""
    mt, client = _memory_tools()
    client.call.side_effect = [
        json.dumps({"hits": [_hit(content="recuerdo propio flojo",
                                  score=0.80, owner="david",
                                  point_id="p-a")]}),
        json.dumps({"hits": [_hit(content="recuerdo familiar fuerte",
                                  score=0.95, owner="familia",
                                  point_id="p-b")]}),
    ]

    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "x"}), task="t2", entity="david",
    )

    assert ok is True
    assert text.index("recuerdo familiar fuerte") < text.index(
        "recuerdo propio flojo")


@pytest.mark.asyncio
async def test_recall_owner_familia_es_un_solo_dispatch():
    """Si el hablante YA es la entidad familiar, no hay fusión que hacer:
    un único dispatch (defensa contra duplicar el mismo owner)."""
    mt, client = _memory_tools()
    client.call.return_value = json.dumps({"hits": [
        _hit(content="recuerdo familiar", score=0.9,
             owner="familia", point_id="p-f")]})

    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "x"}), task="t2",
        entity="familia",
    )

    assert ok is True
    assert "recuerdo familiar" in text
    client.call.assert_awaited_once()
    _n, args, _t = client.call.await_args.args
    assert args["owner"] == "familia"


@pytest.mark.asyncio
async def test_recall_formatea_hits_con_procedencia():
    """Cada hit lleva su similitud y, si el punto viene estampado, el
    owner: Jane cita el dato y sabe de qué memoria viene."""
    mt, client = _memory_tools()
    client.call.side_effect = [
        json.dumps({"hits": [_hit(content="dato propio", score=0.91,
                                  owner="david", point_id="p-1")]}),
        json.dumps({"hits": [_hit(content="dato familiar", score=0.88,
                                  owner="familia", point_id="p-2")]}),
    ]

    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "x"}), task="t2", entity="david",
    )

    assert ok is True
    assert "similitud 0.91" in text
    assert "memoria de david" in text
    assert "memoria de familia" in text


@pytest.mark.asyncio
async def test_recall_sin_hits_en_ambos_owners_es_no_match_honesto():
    """Listas vacías en los dos dispatches = la memoria no miente con
    resultados flojos: ok=True y el modelo recibe la orden de no inventar."""
    mt, client = _memory_tools()
    client.call.return_value = json.dumps({"hits": []})

    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "x"}), task="t2", entity="david",
    )

    assert ok is True
    assert "Sin resultados" in text
    assert "NO inventes" in text
    assert client.call.await_count == 2


@pytest.mark.asyncio
async def test_recall_sin_entidad_no_abre_canal():
    """v3-FR-12a: sin entidad resuelta no hay owner que acote la memoria —
    una búsqueda global vería lo ajeno. Nada implícito: tool error."""
    mt, client = _memory_tools()
    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "x"}), task="t6",
    )
    assert ok is False
    assert "entidad" in text
    client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_recall_respuesta_malformada_es_falso():
    client = AsyncMock()
    client.call.return_value = "esto no es JSON del substrato"
    mt, _ = _memory_tools(client)

    ok, text = await mt.execute(
        _call("memory_recall", {"consulta": "x"}), task="t3", entity="david",
    )

    assert ok is False
    assert "forma inesperada" in text


# --- memory_share → recall owner=familia + dispatch de la copia (12b) --

@pytest.mark.asyncio
async def test_share_recuerda_previo_y_despacha_copia_owner_familia():
    """v3-FR-12b: compartir es un recall owner=familia (idempotencia) y,
    si no hay copia, un re-dispatch con el sobre entity=familia — el
    substrato estampa owner=familia a la escritura (ADR-012-004) y
    actor=quien comparte queda como traza. Payload clave a clave."""
    mt, client = _memory_tools()
    client.call.side_effect = [
        json.dumps({"hits": []}),          # idempotencia: no hay copia
        json.dumps(DISPATCH),              # dispatch de la copia
    ]

    ok, text = await mt.execute(
        _call("memory_share", {"texto": "La boda de la prima es en mayo"}),
        task="t7", entity="david", actor="@david",
    )

    assert ok is True
    assert "Compartido" in text
    assert DISPATCH["task_id"] in text
    assert client.call.await_count == 2
    check, args, _t = client.call.await_args_list[0].args
    assert check == "coreai_search_context"
    assert args["owner"] == "familia"
    assert args["query"] == "La boda de la prima es en mayo"
    assert set(args.keys()) == {"query", "project", "owner", "top_k"}
    dname, dargs, _t = client.call.await_args_list[1].args
    assert dname == "coreai_dispatch_task"
    assert dargs["task_type"] == "vectorize_event"
    assert dargs["task_payload"] == {"content": "La boda de la prima es en mayo",
                                     "project": "lifeos"}
    assert dargs["entity"] == "familia"
    assert dargs["actor"] == "@david"


@pytest.mark.asyncio
async def test_share_arg_extra_del_modelo_nunca_llega_al_substrato():
    """La copia sale SIEMPRE con el sobre limpio: lo que el modelo
    alucine (entity, owner, shared_from...) rebota en extra=forbid."""
    mt, client = _memory_tools()
    client.call.side_effect = [
        json.dumps({"hits": []}),
        json.dumps(DISPATCH),
    ]

    ok, _ = await mt.execute(
        _call("memory_share", {"texto": "dato", "owner": "fake",
                                "shared_from": "fake"}),
        task="t7", entity="david", actor="@david",
    )

    assert ok is True
    _n, dargs, _t = client.call.await_args_list[1].args
    assert set(dargs.keys()) == {"task_type", "task_payload", "entity", "actor"}
    assert set(dargs["task_payload"].keys()) == {"content", "project"}
    assert dargs["entity"] == "familia"
    assert "shared_from" not in dargs["task_payload"]


@pytest.mark.asyncio
async def test_share_idempotente_no_duplica():
    """DoD del 12b: re-compartir no duplica. Si el recall owner=familia
    devuelve el contenido EXACTO, no se despacha copia nueva."""
    mt, client = _memory_tools()
    client.call.return_value = json.dumps({"hits": [
        _hit(content="La boda de la prima es en mayo", score=0.99,
             owner="familia", point_id="p-copi")]})

    ok, text = await mt.execute(
        _call("memory_share", {"texto": "La boda de la prima es en mayo"}),
        task="t7", entity="david", actor="@david",
    )

    assert ok is True
    assert "Ya estaba compartido" in text
    client.call.assert_awaited_once()  # solo el recall, cero dispatch


@pytest.mark.asyncio
async def test_share_idempotencia_es_match_exacto_no_similitud():
    """Un hit familiar PARECIDO pero distinto NO bloquea el compartir:
    solo el contenido exacto cuenta como ya-compartido."""
    mt, client = _memory_tools()
    client.call.side_effect = [
        json.dumps({"hits": [_hit(content="La boda de la prima es en junio",
                                   score=0.95, owner="familia",
                                   point_id="p-otro")]}),
        json.dumps(DISPATCH),
    ]

    ok, text = await mt.execute(
        _call("memory_share", {"texto": "La boda de la prima es en mayo"}),
        task="t7", entity="david", actor="@david",
    )

    assert ok is True
    assert "Compartido" in text
    assert client.call.await_count == 2


@pytest.mark.asyncio
async def test_share_del_propio_familia_no_abre_canal():
    """Quien habla YA es la familia: su memoria ya es la compartida, no
    hay copia que despachar (defensa del 12a aplicada al compartir)."""
    mt, client = _memory_tools()

    ok, text = await mt.execute(
        _call("memory_share", {"texto": "dato familiar"}),
        task="t7", entity="familia", actor="familia",
    )

    assert ok is True
    assert "ya vive en la memoria familiar" in text
    client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_share_sin_identidad_no_abre_canal():
    """Sin entity+actor resueltos no hay dispatch implícito a
    system_default (misma puerta que el save)."""
    mt, client = _memory_tools()
    ok, text = await mt.execute(
        _call("memory_share", {"texto": "dato"}), task="t7", entity="david",
    )
    assert ok is False
    assert "actor" in text
    client.call.assert_not_awaited()

    ok, text = await mt.execute(
        _call("memory_share", {"texto": "dato"}), task="t7",
    )
    assert ok is False
    assert "entidad" in text
    client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_share_texto_vacio_no_abre_canal():
    mt, client = _memory_tools()
    ok, text = await mt.execute(_call("memory_share", {"texto": "  "}), task="t7")
    assert ok is False
    client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_share_respuesta_malformada_es_falso():
    client = AsyncMock()
    client.call.return_value = "esto no es JSON del substrato"
    mt, _ = _memory_tools(client)

    ok, text = await mt.execute(
        _call("memory_share", {"texto": "dato"}), task="t7",
        entity="david", actor="@david",
    )

    assert ok is False
    assert "forma inesperada" in text


@pytest.mark.asyncio
async def test_share_fallo_de_substrato_se_devuelve_como_tool_error():
    from src.bot.mcp import SubstrateError
    client = AsyncMock()
    client.call.side_effect = SubstrateError("core-mcp caído")
    mt, _ = _memory_tools(client)

    ok, text = await mt.execute(
        _call("memory_share", {"texto": "dato"}), task="t7",
        entity="david", actor="@david",
    )

    assert ok is False
    assert "core-mcp caído" in text
    assert "reintentar" in text


# --- fallos: NINGÚN path lanza, el loop es inmortal ---------------------

@pytest.mark.asyncio
async def test_fallo_de_substrato_se_devuelve_como_tool_error():
    from src.bot.mcp import SubstrateError
    client = AsyncMock()
    client.call.side_effect = SubstrateError("core-mcp caído")
    mt, _ = _memory_tools(client)

    ok, text = await mt.execute(
        _call("memory_save", {"texto": "dato"}), task="t3",
        entity="david", actor="@david",
    )

    assert ok is False
    assert "core-mcp caído" in text
    assert "reintentar" in text


@pytest.mark.asyncio
async def test_respuesta_de_dispatch_malformada_es_falso():
    client = AsyncMock()
    client.call.return_value = "esto no es JSON del substrato"
    mt, _ = _memory_tools(client)

    ok, text = await mt.execute(
        _call("memory_save", {"texto": "dato"}), task="t3",
        entity="david", actor="@david",
    )

    assert ok is False
    assert "forma inesperada" in text


@pytest.mark.asyncio
async def test_argumentos_json_invalidos_no_abre_canal():
    mt, client = _memory_tools()
    bad = {"id": "call_9", "type": "function",
           "function": {"name": "memory_save", "arguments": "{texto: roto"}}
    ok, text = await mt.execute(bad, task="t4")
    assert ok is False
    client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_alucinada_fuera_de_superficie_se_rebota():
    mt, client = _memory_tools()
    ok, text = await mt.execute(_call("coreai_retry_failed_task", {"task_id": "x"}), task="t5")
    assert ok is False
    assert "desconocida" in text
    client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_sin_identidad_no_abre_canal():
    """Sin entity+actor resueltos no hay dispatch implícito a system_default."""
    mt, client = _memory_tools()
    ok, text = await mt.execute(_call("memory_save", {"texto": "dato"}), task="t6")
    assert ok is False
    assert "entidad" in text or "actor" in text
    client.call.assert_not_awaited()
