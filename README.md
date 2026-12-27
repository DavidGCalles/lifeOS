# LifeOS v3 — edge client de coreAI

Rama de rework greenfield (EPIC #156). Este repo es el EDGE: consume coreAI
como substrate via submodule + include. Cero GCP, todo on-prem.

## Arranque (v3-FR-01 + v3-FR-02a + v3-FR-02b + v3-FR-04)

1. `scripts/bootstrap.sh` — materializa el submodule `coreAI/`
2. `cp coreAI/.envExample coreAI/.env` — edita `LOCAL_LLM_API_BASE` y passwords
3. `cp .env.example .env` — pon `TELEGRAM_BOT_TOKEN` (de @BotFather) y, si
   quieres, `ALLOWED_CHAT_ID` (whitelist de chats 1:1)
4. `docker compose up -d` — levanta edge + coreAI (postgres, qdrant, litellm,
   infinity, core-mcp, worker-node, observabilidad) **+ edge-bot**
5. `docker compose ps` — healthchecks en verde: memoria (postgres/qdrant),
   gateway LLM (litellm), worker (worker-node) y edge-bot

> **Si ya tenías la imagen del bot buildada antes de v3-FR-02b**: esta fase
> añade el SDK MCP a `requirements.txt` → el arranque exige REBUILD
> (`docker compose build edge-bot && docker compose up -d --no-deps edge-bot`).

## Rebuild rápido del edge-bot (léelo ANTES de cualquier `--build`)

Con `include`, coreAI y el edge son UN solo proyecto: `docker compose up -d
--build <servicio>` aplica el build a TODO lo que el comando arranca,
dependencias incluidas (`edge-bot → litellm → infinity`). El build de
Infinity (copia de los kits de modelos al contexto de build) es el más caro
del stack y NO siempre sale de caché: un `--build` descuidado son ~10
minutos de build que no necesitas para tocar el bot.

- Primera puesta en marcha: `docker compose up -d` — builda las imágenes
  que falten (una sola vez).
- Iterar sobre código del edge: `docker compose build edge-bot` y luego
  `docker compose up -d --no-deps edge-bot`.
- Levantar solo el bot: `docker compose up -d edge-bot` (las dependencias ya
  corriendo no se tocan).
- A pelo, `docker compose up -d --build` (sin servicio) solo si de verdad
  toca rebuild de todo el stack.

## v3-FR-02a: loop del bot E2E (edge-bot)

Telegram 1:1 → Jane (persona por defecto, prompt nativo en
`src/bot/prompts.py`) → LLM vía gateway de coreAI (litellm, modelo
`local-fallback`) → respuesta al chat.

- **Transporte:** long polling tras una interfaz (`src/bot/transport/`). Con
  `timeout=50` Telegram responde en cuanto llega el update; un webhook futuro
  sería otro módulo del mismo contrato (exige URL pública, fuera de on-prem).
- **Memoria efímera:** rolling window de los últimos 5 mensajes por chat, en
  RAM (`src/bot/ephemeral_memory.py`), módulo aislado y swapeable. **El edge
  no persiste nada propio**: sin volúmenes ni DB.
- **Nota de arranque:** `edge-bot` espera a que `litellm` esté healthy, y el
  gateway a su vez espera a Infinity (la carga de kits tarda minutos la
  primera vez). No es un cuelgue: es gating.

## v3-FR-02b: memoria vía dispatch MCP (#169)

Jane tiene DOS tools de borde (`src/bot/memory_tools.py`) que el edge
traduce a los contratos del substrato por MCP (`src/bot/mcp.py`, cliente
streamable HTTP contra `core-mcp:8000`, sesión por llamada, SDK pin
`mcp==2.1.1`):

- `memory_save(texto)` → `coreai_dispatch_task` (VECTORIZE_EVENT,
  `project=lifeos`). **Write-then-read** (ADR-005 del substrado): el
  dispatch aceptado YA es el acuse (task_id); la vectorización es
  background del worker y no se espera ni se verifica con search.
- `memory_recall(consulta)` → `coreai_search_context` (recall síncrono
  read-only, `project=lifeos`, top_k 5, umbral 0.7 del substrato;
  lista vacía = no-match honesto).

La persona NO ve la superficie cruda de core-mcp (6 tools, admin de DLQ
incluido): el mapeo fijo de dos entradas acota el rango de error del
modelo — aunque alucine argumentos o tools, al substrato solo pueden
salir estos dos dispatches con payload limpio (`extra=forbid` en ambos
contratos del substrado; el payload se construye clave a clave).

- **Loop de function calling:** bounded a `LLM_MAX_TOOL_ROUNDS` (default
  3). Cada ronda es un pase del LLM: con un modelo de razonamiento local
  (~20 s/pase) un "recuérdame X" ronda los 40 s. Al agotarse el cupo, el
  tools param se retira y el modelo responde con texto.
- **Fallos:** un error de core-mcp o un isError del substrato NO matan el
  loop ni se registran como turno: Jane lo comunica y ofrece reintentar.
- **Proyecto:** `LIFEOS_MEMORY_PROJECT` (default `lifeos`) namespacea las
  memorias de este inquilino en la unified memory de coreAI.
- **Tests:** `pip install -r requirements-dev.txt && pytest` — traducción
  hermética con el cliente MCP mockeado (`tests/test_memory_tools.py`),
  sin red ni coreAI corriendo.

### DoD de v3-FR-02b

- [ ] "Recuérdame X" por Telegram 1:1 → Jane guarda en coreAI vía dispatch
      (registro aceptado con task_id; vectorización por el worker)
- [ ] "¿Qué te dije de X?" → Jane recupera desde coreAI vía recall y responde
- [ ] El edge no tiene almacenamiento de memoria propio (la ventana efímera
      es contexto conversacional en RAM; la persistencia es solo la de coreAI)

### DoD de v3-FR-02a

- [ ] Escribir por Telegram 1:1 y recibir respuesta coherente de la persona por defecto
- [ ] El edge no persiste nada propio (sin memoria; como mucho estado de sesión efímero)

## v3-FR-04: Jane por defecto, sin CrewAI (#163)

- **Prompt nativo:** `src/bot/prompts.py`. Jane atiende todo lo conversacional
  por defecto. La carpeta `personas/` se fue de la rama: el yaml legacy (router
  + catálogo de tools falsos) queda salvado en main (congelado desde feb 2026)
  y en el commit «El Tajo» de la rama de rework. Sin doble fuente de verdad.
- **Sin handoff automático:** otras personas se invocan por **mención
  explícita** (v3-FR-06); el prompt de Jane no deriva a nadie.
- **Cero CrewAI:** requirements ya limpio; la guarda `tests/test_no_crewai.py`
  falla si crewai reaparece en `src/` o en los manifests. Tests del prompt en
  `tests/test_prompts.py`.

### DoD de v3-FR-04

- [x] Mensaje general en 1:1 lo atiende Jane (verificado E2E en docker-dev, 22 dic 2026)
- [ ] Cero dependencia de CrewAI en el edge (guarda test_no_crewai)

## v3-FR-11a: registro de identidad (#187)

- **Registro local** `src/bot/identity.py`: mapeo `telegram_id→entity_id`
  con estados PENDING (alta pedida) y ADMIN (autorizado). La entidad nace
  en el substrato solo con la autorización de un ADMIN
  (`coreai_register_entity`, origin=runtime).
- **Puerta en `main.py`** (`src/bot/identity_gate.py`): un desconocido que
  escribe 1:1 queda PENDING con aviso; un PENDING recibe aviso de que sigue
  pendiente; un ADMIN tiene los comandos `/pendientes` (catálogo de altas) y
  `/autorizar <telegram_id>`. Todo lo demás vuelve a Jane intacto.
- **Bootstrap del primer ADMIN**: `IDENTITY_ADMIN_TG` +
  `IDENTITY_ADMIN_SLUG` en el `.env` (raíz de confianza local; el primer
  ADMIN no puede nacer de una alta runtime). Persistencia JSON opcional con
  `IDENTITY_REGISTRY_PATH`.
- **Tests**: `tests/test_identity.py` + `tests/test_identity_gate.py`.

### DoD de v3-FR-11a

- [x] Tests herméticos verdes (registro + puerta, mock del contrato
      `coreai_register_entity`)
- [ ] E2E en docker-dev: desconocido → PENDING; ADMIN `/pendientes` +
      `/autorizar` → entidad con `origin=runtime`; el siguiente dispatch
      resuelve `entity_id`

## v3-FR-12a: recall con owner por defecto + fusión familiar (#184)

- **Recall 1:1 con identidad**: `memory_recall` exige entidad resuelta (la
  puerta del 11a garantiza que a Jane solo llegan ADMIN) y lanza DOS
  dispatches a `coreai_search_context`: uno con `owner` = entidad del
  hablante (memoria propia) y otro con `owner` = entidad familiar
  (`LIFEOS_FAMILY_ENTITY`, default `familia`). Fusión con dedupe por
  `point_id` y merge global ordenado por similitud.
- **El edge NO filtra por visibilidad** (ADR-018): cada dispatch solo ve
  lo que su `owner` autoriza; el filtro `owner` del substrato
  (ADR-012-005) es el que impide ver lo privado. Sin entidad resuelta no
  hay búsqueda (nada implícito a `system_default`).
- **Tests**: `tests/test_memory_tools.py` (dos dispatches con owner
  distinto, fusión con dedupe, owner por defecto = entidad del hablante).

### DoD de v3-FR-12a

- [ ] Tests herméticos verdes (mock del contrato `RecallTextRequest`)
- [ ] E2E en docker-dev: un recuerdo familiar y uno propio se recuperan
      ambos en 1:1 (pendiente de David, junto con el 12c #177)

## v3-FR-12b: compartir retroactivo a familia (#183)

- **`memory_share(texto)`**: comparte a la memoria familiar un recuerdo ya
  guardado en la propia (mecanismo 2 del ADR-018: multiplicidad deliberada,
  dos puntos con el mismo content y owners distintos). Jane pasa el texto
  exacto del recuerdo; el original privado queda intacto.
- **La copia nace por el sobre del dispatch**: mismo contrato
  `vectorize_event` (`{content, project}`, extra=forbid) con `entity` =
  entidad familiar (`LIFEOS_FAMILY_ENTITY`, default `familia`) — el
  substrato estampa `owner=familia` a la escritura (ADR-012-004) — y
  `actor` = quien comparte, como traza de procedencia de la copia.
- **Idempotente** (DoD: re-compartir no duplica): ANTES de despachar, un
  recall `owner=familia` con el propio texto como consulta; si algún hit
  coincide EXACTO en contenido, el recuerdo ya estaba compartido y no se
  crea copia nueva. Match exacto, no por similitud: un recuerdo parecido
  pero distinto sí se comparte.
- **Defensas**: quien habla ya es la familia → no-op honesto (su memoria
  ya es la compartida); sin entity+actor resueltos no hay dispatch
  (misma puerta que el save, nada implícito a `system_default`).
- **Tests**: `tests/test_memory_tools.py` (traducción de la copia,
  idempotencia por match exacto, defensa familia, sin identidad).
- **Vínculo metadata PENDIENTE (bloqueo de substrato)**: el DoD pide el
  vínculo original↔copia en metadata (`shared_from`/`shared_to`), pero
  `VectorizeEventPayload` es extra=forbid y el worker de coreAI escribe
  `metadata={}` en `vectorize_event` — el vínculo NO puede viajar en el
  payload ni estamparlo el edge. Trazabilidad v1: el `actor` de la copia.
  Estampar `shared_from`/`shared_to` exige evolución del substrato coreAI
  (contrato + handler): decisión de David, documentada en la PR del 12b.

### DoD de v3-FR-12b

- [ ] Tests herméticos verdes: compartir crea la copia con owner=familia
      vía sobre del dispatch; idempotente (re-compartir no duplica) — el
      vínculo en metadata queda bloqueado por el contrato del substrato
- [ ] E2E en docker-dev: tras compartir, el recall con owner=familia
      devuelve la copia (verificable vía `coreai_search_context`)

## DoD de v3-FR-01

- [ ] `docker compose up` levanta edge + coreAI sin credenciales GCP
- [ ] Healthchecks en verde: PG/Qdrant, litellm, worker
- [ ] Cero referencias a Cloud Build/Run/Scheduler/Firestore en el compose del edge

## Notas

- El gitlink del submodule se materializa con `scripts/bootstrap.sh` (un
  `git submodule add` local); el compose referencia `coreAI/docker-compose.yml`
  via `include`.
- Los healthchecks de qdrant/litellm/worker los define el compose del edge
  como override; coreAI no se modifica.
- `edge-bot` es el primer servicio propio del edge: build local
  (`Dockerfile`), sin puertos publicados (solo llamadas salientes a Telegram,
  al gateway y a core-mcp), logs a Loki con task-UUID por update.
