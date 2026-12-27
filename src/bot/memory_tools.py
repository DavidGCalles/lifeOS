"""Tools de borde para la persona — v3-FR-02b (#169).

Traducción ACOTADA entre la superficie de la persona (3 tools) y los
contratos del substrato por MCP (diseño aprobado en el issue):

    memory_save(texto)      → coreai_dispatch_task
                              {task_type: vectorize_event,
                               task_payload: {content, project},
                               entity, actor}  # identidad en el SOBRE (#188)
    memory_recall(consulta) → coreai_search_context ×2 (#184)
                              {query, project, owner}
                              owners: entidad del hablante + familia
    memory_share(texto)     → recall owner=familia (idempotencia, #183)
                              + coreai_dispatch_task
                              {task_type: vectorize_event,
                               task_payload: {content, project},
                               entity: familia, actor: quien comparte}

La persona NO ve la superficie cruda de core-mcp (6 tools, admin de DLQ
incluido): el edge curar su superficie es parte de ser dueño del loop
interactivo (substrate, not a brain). El mapeo fijo acota el rango de
error del modelo: aunque el LLM alucine argumentos o tools, al substrato
solo pueden salir estos tres dispatches con payload limpio.

Contratos del substrato [REPO coreAI]: VECTORIZE_EVENT es extra=forbid
({content, project, domain, visibility}) y RecallTextRequest también
(extra=forbid, {query, project, owner, top_k}) — por eso el payload SE
CONSTRUYE aquí clave a clave: jamás se reenvía el dict crudo del modelo.
El vínculo shared_from/shared_to del 12b (#183) NO puede viajar en el
payload (extra=forbid lo rebota): ver la nota de _tool_memory_share.

Semántica write-then-read (ADR-005): el dispatch YA ES el acuse
(task_id + status); la vectorización real es background del worker y
NO se espera ni se infiere del search.
"""
import json
import logging

from .mcp import SubstrateError

log = logging.getLogger("edge-bot.memory")

# top_k del recall: el default del substrato es 5; se fija explícito para
# que la persona sepa cuánto contexto recibe sin depender del default
RECALL_TOP_K = 5

# Superficie OpenAI que se declara al LLM en cada petición de chat
EDGE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "memory_save",
            "description": (
                "Guarda un hecho durable en la memoria persistente "
                "compartida. Úsala cuando el usuario pida recordar algo "
                "(«recuérdame...», «apunta...», «no olvides...») o afirme "
                "un dato explícito y duradero (preferencia, decisión, "
                "contacto, plan). El texto debe ser UNA frase "
                "autocontenida, sin pronombres sin antecedente: es "
                "exactamente lo que se recuperará en el futuro."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "texto": {
                        "type": "string",
                        "description": (
                            "El hecho a recordar, en una frase "
                            "autocontenida y afirmativa."
                        ),
                    }
                },
                "required": ["texto"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_recall",
            "description": (
                "Recupera de la memoria persistente (la propia del "
                "hablante y la familiar compartida) lo guardado o dicho "
                "antes. Úsala cuando el usuario pregunte por algo anterior "
                "(«¿qué te dije de...?», «¿te acuerdas de...?», «¿qué "
                "tengo pendiente de...?») o cuando un hecho previo sea "
                "relevante para la respuesta actual."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "consulta": {
                        "type": "string",
                        "description": (
                            "Qué buscar en la memoria, en lenguaje natural: "
                            "el tema o el hecho concreto que interesa."
                        ),
                    }
                },
                "required": ["consulta"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_share",
            "description": (
                "Comparte con la memoria familiar un recuerdo ya guardado "
                "en la propia: crea una copia visible para toda la familia "
                "(el original privado queda intacto). Úsala cuando el "
                "usuario pida compartir algo con la familia («comparte "
                "esto con la familia», «que la familia sepa...»). Pasa el "
                "texto exacto del recuerdo tal como se guardó, en una "
                "frase autocontenida; si lo que se comparte no está "
                "guardado todavía, guárdalo primero con memory_save."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "texto": {
                        "type": "string",
                        "description": (
                            "El recuerdo a compartir, con el texto exacto "
                            "con el que vive en la memoria."
                        ),
                    }
                },
                "required": ["texto"],
                "additionalProperties": False,
            },
        },
    },
]


class MemoryTools:
    """Ejecutor de las 3 tools de borde. Recibe el cliente MCP inyectado
    (testable: el transporte se mockea), no sabe nada de Telegram ni del LLM."""

    def __init__(self, client, project: str, family_entity: str = "familia"):
        self._client = client
        self._project = project
        # v3-FR-12a (#184): slug de la entidad familiar, segundo owner del
        # recall 1:1 (la fusión propia+familiar es negocio del edge) y
        # destino de la copia del 12b (#183)
        self._family = family_entity

    async def execute(
        self, call: dict, task: str = "-", *, entity: str | None = None, actor: str | None = None
    ) -> tuple[bool, str]:
        """Ejecuta UN tool_call del LLM. Devuelve (ok, texto_para_el_modelo).

        ok=False → fallo de tool: el texto del resultado se lo dice al
        modelo (Jane lo comunica), y el llamador marca el turno como no
        registrable. NINGÚN path lanza excepción: el loop del bot es
        inmortal por diseño (lección del 02a).
        """
        name = ((call.get("function") or {}).get("name")) or call.get("name")
        try:
            arguments = json.loads((call.get("function") or {}).get("arguments") or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("los argumentos no son un objeto JSON")
        except (ValueError, TypeError) as e:
            return False, (
                f"Argumentos de tool inválidos ({type(e).__name__}: {e}). "
                "Vuelve a emitir la llamada con JSON válido o responde sin "
                "usar la herramienta."
            )

        dispatch = getattr(self, f"_tool_{name}", None)
        if dispatch is None:
            # la superficie es EXACTAMENTE las tres tools: cualquier otra
            # cosa que el modelo alucine no tiene traducción
            return False, (
                f"Herramienta desconocida: {name!r}. Tu superficie es "
                "exactamente memory_save, memory_recall y memory_share."
            )

        if name in ("memory_save", "memory_share"):
            raw_args = arguments.get("texto")
        else:
            raw_args = arguments.get("consulta")
        if not isinstance(raw_args, str) or not raw_args.strip():
            return False, (
                f"Falta el argumento de texto de {name} (vacío o de tipo "
                "incorrecto). Vuelve a emitir la llamada con el texto."
            )
        raw_args = raw_args.strip()

        try:
            if not isinstance(entity, str) or not entity.strip():
                # v3-FR-12a: el recall TAMBIÉN exige entidad resuelta —
                # sin owner no hay memoria acotada y una búsqueda global
                # vería lo ajeno: nada implícito a system_default
                return False, (
                    "No hay entidad resuelta para este mensaje: "
                    "no se despacha a la memoria."
                )
            entity = entity.strip()
            if name in ("memory_save", "memory_share"):
                if not isinstance(actor, str) or not actor.strip():
                    return False, (
                        "No hay actor resuelto para este mensaje: "
                        "no se despacha a la memoria."
                    )
                if len(actor.strip()) > 128:
                    return False, (
                        "El actor supera el techo de 128 caracteres: "
                        "no se despacha a la memoria."
                    )
                return True, await dispatch(
                    raw_args, task, entity=entity, actor=actor.strip()
                )
            return True, await dispatch(raw_args, task, entity=entity)
        except SubstrateError as e:
            log.error("task=%s tool=%s fallo de substrato: %s", task, name, e)
            return False, (
                f"Fallo hablando con la memoria persistente: {e}. "
                "Comunícalo al usuario con naturalidad y ofrele reintentar."
            )
        except Exception as e:
            # defensa final: nada de una tool puede tumbar el loop
            log.exception("task=%s tool=%s excepción no prevista", task, name)
            return False, (
                f"Fallo inesperado en {name} ({type(e).__name__}: {e}). "
                "Comunícalo al usuario con naturalidad."
            )

    # --- memory_save -----------------------------------------------

    async def _tool_memory_save(
        self, texto: str, task: str, *, entity: str, actor: str
    ) -> str:
        # payload construido clave a clave (extra=forbid en el contrato):
        # argumentos de más del modelo NUNCA llegan al substrato
        payload = {"content": texto, "project": self._project}
        # Identidad en el SOBRE del dispatch, jamás dentro de task_payload
        # (VectorizeEventPayload es extra=forbid, patrón ADR-012 D6).
        raw = await self._client.call(
            "coreai_dispatch_task",
            {
                "task_type": "vectorize_event",
                "task_payload": payload,
                "entity": entity,
                "actor": actor,
            },
            task,
        )
        try:
            data = json.loads(raw)
            task_id, status = data["task_id"], data["status"]
        except (ValueError, KeyError, TypeError) as e:
            raise SubstrateError(
                f"respuesta de dispatch con forma inesperada "
                f"(esperaba task_id y status): {type(e).__name__}: {e} — "
                f"raw: {raw[:200]}"
            ) from e
        log.info(
            "task=%s memory_save ok: registro aceptado por la frontera "
            "(substrato task_id=%s status=%s, vectorizacion en background)",
            task, task_id, status,
        )
        # write-then-read (ADR-005): el dispatch ACEPTADO es el acuse; no se
        # espera al worker ni se verifica con search. El texto se lo da al
        # modelo para que confirme al usuario con naturalidad.
        return (
            f"Registrado: la memoria ha aceptado el hecho "
            f"(registro {task_id}, estado {status}; la indexación completa "
            "ocurre en segundo plano, NO la verifiques ni la anuncies). "
            "Confirma al usuario de forma natural."
        )

    # --- memory_share (v3-FR-12b, #183) -----------------------------

    async def _tool_memory_share(
        self, texto: str, task: str, *, entity: str, actor: str
    ) -> str:
        """Compartir retroactivo a familia: re-dispatch de una COPIA del
        recuerdo con titularidad familiar (mecanismo 2 del ADR-018).

        La copia nace por el MISMO contrato vectorize_event con el sobre
        entity=familia: el substrato estampa owner=familia a la escritura
        (ADR-012-004) y actor=quien comparte queda como traza de
        procedencia. El original (owner=miembro) NO se toca: multiplicidad
        deliberada, dos puntos con el mismo content y owners distintos.

        Idempotencia (DoD del 12b: re-compartir no duplica): ANTES de
        despachar, un recall owner=familia con el propio texto como
        consulta; si algún hit coincide EXACTO en contenido, el recuerdo
        ya estaba compartido y NO se despacha copia nueva. Match exacto
        (no por similitud): un recuerdo parecido pero distinto SÍ se
        comparte — la similitud alta sola no es duplicado.

        NOTA DE CONTRATO (bloqueo del vínculo metadata): el DoD pide el
        vínculo original↔copia en metadata (shared_from/shared_to), pero
        VectorizeEventPayload es extra=forbid ({content, project, domain,
        visibility}) y el worker del substrato escribe metadata={} para
        vectorize_event — el vínculo NO puede viajar en el payload ni
        estamparlo el edge. La traza disponible v1 es el actor de la copia
        (quien compartió). Estampar shared_from/shared_to exige evolución
        del substrato coreAI (contrato + handler): decisión de David,
        documentada en la PR del 12b.
        """
        if entity == self._family:
            # el hablante YA es la entidad familiar: su memoria ya es la
            # compartida, no hay copia que hacer (defensa del 12a aplicada
            # al compartir)
            return (
                "Ese recuerdo ya vive en la memoria familiar: quien habla "
                "ES la familia, no hace falta compartirlo. Dilo al "
                "usuario con naturalidad."
            )
        # idempotencia: ¿está ya la copia en la memoria familiar?
        raw = await self._client.call(
            "coreai_search_context",
            # RecallTextRequest es extra=forbid: solo claves del contrato
            {"query": texto, "project": self._project,
             "owner": self._family, "top_k": RECALL_TOP_K},
            task,
        )
        try:
            hits = json.loads(raw).get("hits") or []
        except (ValueError, TypeError) as e:
            raise SubstrateError(
                f"respuesta de recall con forma inesperada: "
                f"{type(e).__name__}: {e} — raw: {raw[:200]}"
            ) from e
        ya_compartido = any(
            (hit.get("content") or "").strip() == texto for hit in hits
        )
        if ya_compartido:
            log.info(
                "task=%s memory_share idempotente: la copia familiar ya "
                "existe para %r — no se despacha duplicado", task, texto[:80],
            )
            return (
                "Ya estaba compartido: la memoria familiar ya contiene ese "
                "recuerdo exacto, no se ha creado ninguna copia nueva. "
                "Confírmalo al usuario con naturalidad."
            )
        # la copia: mismo contenido, titularidad familiar. El sobre lleva
        # entity=familia (el substrato estampa owner=familia) y actor=
        # quien comparte (traza de procedencia de la copia).
        raw = await self._client.call(
            "coreai_dispatch_task",
            {
                "task_type": "vectorize_event",
                "task_payload": {"content": texto, "project": self._project},
                "entity": self._family,
                "actor": actor,
            },
            task,
        )
        try:
            data = json.loads(raw)
            task_id, status = data["task_id"], data["status"]
        except (ValueError, KeyError, TypeError) as e:
            raise SubstrateError(
                f"respuesta de dispatch con forma inesperada "
                f"(esperaba task_id y status): {type(e).__name__}: {e} — "
                f"raw: {raw[:200]}"
            ) from e
        log.info(
            "task=%s memory_share ok: copia familiar aceptada por la "
            "frontera (substrato task_id=%s status=%s, compartido por %s)",
            task, task_id, status, actor,
        )
        return (
            f"Compartido: la memoria familiar ha aceptado la copia del "
            f"recuerdo (registro {task_id}, estado {status}; la indexación "
            "completa ocurre en segundo plano, NO la verifiques ni la "
            "anuncies). El original privado queda intacto. Confirma al "
            "usuario de forma natural."
        )

    # --- memory_recall ---------------------------------------------

    async def _tool_memory_recall(
        self, consulta: str, task: str, *, entity: str
    ) -> str:
        # v3-FR-12a (#184): en 1:1 el recall funde la memoria PROPIA del
        # hablante (owner = entidad resuelta por la puerta del 11a) con la
        # FAMILIAR (owner = entidad familiar): dos dispatches, dedupe por
        # point_id y merge global ordenado por similitud. El edge NO
        # filtra por visibilidad (ADR-018): cada dispatch solo VE lo que
        # su owner autoriza — el filtro owner del substrato (ADR-012-005)
        # es el que impide que lo privado ajeno llegue a Jane.
        owners = [entity] if entity == self._family else [entity, self._family]
        merged: dict[str, dict] = {}
        for owner in owners:
            raw = await self._client.call(
                "coreai_search_context",
                # RecallTextRequest es extra=forbid: solo claves del
                # contrato, ahora con el owner que acota la búsqueda
                {"query": consulta, "project": self._project,
                 "owner": owner, "top_k": RECALL_TOP_K},
                task,
            )
            try:
                hits = json.loads(raw).get("hits") or []
            except (ValueError, TypeError) as e:
                raise SubstrateError(
                    f"respuesta de recall con forma inesperada: "
                    f"{type(e).__name__}: {e} — raw: {raw[:200]}"
                ) from e
            for hit in hits:
                # dedupe por id de punto: un mismo punto solo cruza ambos
                # dispatches si un owner incluye al otro (defensa)
                pid = hit.get("point_id")
                key = pid if pid else f"{owner}:{len(merged)}"
                merged.setdefault(key, hit)
        results = sorted(
            merged.values(),
            key=lambda h: (h.get("score") is None, -(h.get("score") or 0.0)),
        )
        if not results:
            # no-match honesto del substrato (umbral 0.7): lista vacía NO
            # es fallo — la memoria no miente con resultados flojos
            log.info(
                "task=%s memory_recall sin resultados para %r (owners=%s)",
                task, consulta[:80], owners,
            )
            return (
                "Sin resultados en la memoria persistente para esa "
                "consulta. Dilo tal cual; NO inventes recuerdos."
            )
        lines = []
        for hit in results:
            content = (hit.get("content") or "").strip() or "(sin texto)"
            score = hit.get("score")
            score_txt = f"{score:.2f}" if isinstance(score, (int, float)) else "?"
            hit_owner = hit.get("owner")
            owner_txt = f", memoria de {hit_owner}" if hit_owner else ""
            lines.append(f"- {content} (similitud {score_txt}{owner_txt})")
        log.info(
            "task=%s memory_recall %d hits tras fusionar owners=%s para %r",
            task, len(results), owners, consulta[:80],
        )
        return (
            "La memoria persistente devolvió estos registros:\n"
            + "\n".join(lines)
            + "\nÚsalos para responder; cita lo relevante y no añadas "
            "datos que no estén ahí."
        )
